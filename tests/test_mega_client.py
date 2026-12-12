import asyncio
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from bot.helper.ext_utils.exceptions import DirectDownloadLinkException
from bot.helper.mirror_leech_utils.download_utils import mega_client as mc

def _resp(body, status=200, headers=None):
    return SimpleNamespace(
        status_code=status, headers=headers or {}, json=lambda: body
    )

class _Client:
    def __init__(self, *responses):
        self.urls = []
        self._responses = list(responses)

    async def get(self, url):
        self.urls.append(url)
        return self._responses.pop(0)

@pytest.fixture(autouse=True)
def _gateway(monkeypatch):
    monkeypatch.setattr(mc, "GATEWAY_BASE", "https://gate.example/")
    async def _no_sleep(_):
        return None

    monkeypatch.setattr(mc, "sleep", _no_sleep)

def test_key_from_node_folds_mega_key():
    raw = bytes(range(32))
    node = {"key_b64": mc.b64url_encode(raw)}
    aes_key, nonce = mc.key_from_node(node)

    assert aes_key == bytes(a ^ b for a, b in zip(raw[:16], raw[16:32]))
    assert nonce == raw[16:24]
    assert len(aes_key) == 16 and len(nonce) == 8

    plain = b"mega decrypts on the client side, block by block!"
    counter = mc.counter_at(nonce, 0)
    assert counter == nonce + bytes(8)
    sealed = Cipher(algorithms.AES(aes_key), modes.CTR(counter)).encryptor().update(plain)
    assert mc.ctr_stream(aes_key, counter).update(sealed) == plain

    with pytest.raises(ValueError):
        mc.key_from_node({"key_b64": mc.b64url_encode(raw[:31])})

def test_counter_at_advances_one_block():
    nonce = b"\x01\x02\x03\x04\x05\x06\x07\x08"
    assert mc.counter_at(nonce, 15) == nonce + bytes(7) + b"\x00"
    assert mc.counter_at(nonce, 16) == nonce + (1).to_bytes(8, "big")
    assert mc.counter_at(nonce, 4096) == nonce + (256).to_bytes(8, "big")

@pytest.mark.parametrize("raw", [b"a", b"ab", b"abc", b"abcd", b"\xff\xfe\xfd", b""])
def test_b64url_round_trip_unpadded(raw):
    encoded = mc.b64url_encode(raw)
    assert "=" not in encoded
    assert "+" not in encoded and "/" not in encoded
    assert mc.b64url_decode(encoded) == raw

def test_b64url_decode_accepts_padding_lengths():
    assert mc.b64url_decode("YQ") == b"a"
    assert mc.b64url_decode("YWI") == b"ab"
    assert mc.b64url_decode("YWJj") == b"abc"
    assert mc.b64url_decode("YQ==") == b"a"
    assert mc.b64url_decode("-_8") == b"\xfb\xff"

@pytest.mark.parametrize(
    "url,expected",
    [
        (
            "https://mega.nz/folder/AAA111#key_222",
            {"kind": "folder", "handle": "AAA111", "key": "key_222"},
        ),
        (
            "https://mega.nz/file/BBB333#key_444",
            {"kind": "file", "handle": "BBB333", "key": "key_444"},
        ),
        (
            "https://mega.nz/#F!CCC555!key_666",
            {"kind": "folder", "handle": "CCC555", "key": "key_666"},
        ),
        (
            "https://mega.nz/#!DDD777!key_888",
            {"kind": "file", "handle": "DDD777", "key": "key_888"},
        ),
        (
            "https://mega.nz/folder/EEE999%23key_aaa",
            {"kind": "folder", "handle": "EEE999", "key": "key_aaa"},
        ),
    ],
)
def test_parse_mega_link_layouts(url, expected):
    assert mc.parse_mega_link(url) == expected

def test_parse_mega_link_target_tail():
    parsed = mc.parse_mega_link(
        "https://mega.nz/folder/ROOT#key/folder/SUBFILE/file/NODE"
    )
    assert parsed["target"] == "NODE"
    assert parsed["target_kind"] == "file"

    parsed = mc.parse_mega_link("https://mega.nz/folder/ROOT#key/folder/SUB")
    assert parsed["target"] == "SUB"
    assert parsed["target_kind"] == "folder"

    assert "target" not in mc.parse_mega_link("https://mega.nz/file/F#k")

def test_parse_mega_link_rejects_unknown():
    with pytest.raises(DirectDownloadLinkException):
        mc.parse_mega_link("https://mega.nz/whatever/AAA")
    with pytest.raises(DirectDownloadLinkException):
        mc.parse_mega_link("https://mega.nz/folder/AAA")

def test_is_mega_link_matches_only_mega_hosts():
    assert mc.is_mega_link("https://mega.nz/file/x#y")
    assert mc.is_mega_link("https://www.mega.io/file/x#y")
    assert mc.is_mega_link("https://mega.co.nz/#!x!y")
    assert not mc.is_mega_link("https://megaupload.nz/file/x#y")
    assert not mc.is_mega_link("https://notmega.nz/file/x#y")

def _query(url):
    return parse_qs(urlparse(url).query)

def test_resolve_link_builds_file_request():
    key_b64 = mc.b64url_encode(bytes(range(32)))
    client = _Client(
        _resp(
            {
                "success": True,
                "kind": "file",
                "handle": "H1",
                "name": "movie.mkv",
                "file": {
                    "handle": "H1",
                    "name": "movie.mkv",
                    "size": 1024,
                    "key_b64": key_b64,
                    "cdn_url": "https://gate.example/download?url=sealed",
                },
            }
        )
    )

    body = asyncio.run(mc.resolve_link(client, "file", "H1", "K1"))

    assert client.urls[0] == (
        "https://gate.example/api/public/mega"
        "?url=https%3A%2F%2Fmega.nz%2Ffile%2FH1%23K1"
    )
    assert body["kind"] == "file"
    assert body["name"] == "movie.mkv"
    assert body["handle"] == "H1"
    assert body["files"][0]["size"] == 1024
    assert body["files"][0]["cdn_url"] == "https://gate.example/download?url=sealed"
    assert body["files"][0]["key_b64"] == key_b64

def test_resolve_link_falls_back_to_share_handle():
    client = _Client(
        _resp({"success": True, "kind": "folder", "files": [], "name": ""})
    )
    body = asyncio.run(mc.resolve_link(client, "folder", "ROOT", "K"))
    assert body["handle"] == "ROOT"
    assert body["files"] == []
    assert client.urls[0] == (
        "https://gate.example/api/public/mega"
        "?url=https%3A%2F%2Fmega.nz%2Ffolder%2FROOT%23K"
    )

def test_list_folder_builds_request_and_filters_target():
    client = _Client(
        _resp(
            {
                "success": True,
                "name": "Share",
                "files": [
                    {"handle": "A", "name": "a.mkv", "parent": "", "size": 1},
                    {"handle": "B", "name": "b.mkv", "parent": "SUB", "size": 2},
                    {
                        "handle": "C",
                        "name": "c.mkv",
                        "parent": "DEEP",
                        "size": 3,
                        "key_b64": "k",
                    },
                ],
                "folders": [
                    {"handle": "SUB", "name": "Sub", "parent": "", "is_folder": True},
                    {"handle": "DEEP", "name": "Deep", "parent": "SUB", "is_folder": True},
                ],
            }
        )
    )

    listed = asyncio.run(mc.list_folder(client, "FOLDER", "KEY"))

    assert client.urls == [
        "https://gate.example/api/public/mega/list?folder=FOLDER&key=KEY"
    ]
    assert listed["name"] == "Share"
    assert [f["handle"] for f in listed["files"]] == ["A", "B", "C"]

    client = _Client(
        _resp(
            {
                "success": True,
                "name": "Share",
                "files": [
                    {"handle": "B", "name": "b.mkv", "parent": "SUB", "size": 2},
                    {
                        "handle": "C",
                        "name": "c.mkv",
                        "parent": "DEEP",
                        "size": 3,
                    },
                ],
                "folders": [
                    {"handle": "SUB", "name": "Sub", "parent": "", "is_folder": True},
                    {"handle": "DEEP", "name": "Deep", "parent": "SUB", "is_folder": True},
                ],
            }
        )
    )
    listed = asyncio.run(mc.list_folder(client, "FOLDER", "KEY", target="SUB"))

    assert [f["handle"] for f in listed["files"]] == ["B", "C"]
    assert [f["path"] for f in listed["files"]] == ["", "Deep"]
    assert listed["name"] == "Sub"

def test_list_folder_target_file_branch():
    client = _Client(
        _resp(
            {
                "success": True,
                "name": "Share",
                "files": [
                    {"handle": "A", "name": "a.mkv", "parent": "", "size": 1},
                    {"handle": "B", "name": "b.mkv", "parent": "", "size": 2},
                ],
            }
        )
    )
    listed = asyncio.run(
        mc.list_folder(client, "F", "K", target="B", target_kind="file")
    )
    assert [f["handle"] for f in listed["files"]] == ["B"]
    assert listed["name"] == "b.mkv"

def test_file_cdn_builds_download_request():
    client = _Client(
        _resp({"success": True, "cdn_url": "https://gate.example/download?url=x", "size": 42})
    )
    cdn_url, size = asyncio.run(mc.file_cdn(client, "FOLDER", "FILE"))

    assert client.urls == [
        "https://gate.example/api/public/mega/download?folder=FOLDER&file=FILE"
    ]
    assert cdn_url == "https://gate.example/download?url=x"
    assert size == 42

def test_file_cdn_without_url_raises():
    client = _Client(_resp({"success": True, "size": 1}))
    with pytest.raises(mc.MegaApiError):
        asyncio.run(mc.file_cdn(client, "F", "X"))

def test_retry_then_success_and_hard_failure():
    client = _Client(
        _resp({}, status=429, headers={"Retry-After": "1"}),
        _resp({"success": True, "kind": "file", "file": {"handle": "H"}}),
    )
    body = asyncio.run(mc.resolve_link(client, "file", "H", "K"))
    assert body["files"][0]["handle"] == "H"
    assert len(client.urls) == 2

    client = _Client(_resp({"success": False, "error": "link not found"}))
    with pytest.raises(mc.MegaApiError):
        asyncio.run(mc.resolve_link(client, "file", "H", "K"))
    assert len(client.urls) == 1

async def test_share_path_cannot_escape_the_task_dir():
    key_b64 = mc.b64url_encode(bytes(range(32)))
    body = {
        "success": True,
        "name": "../Escape",
        "files": [
            {
                "handle": "H1",
                "name": "../../evil.bin",
                "path": "../../etc",
                "size": 10,
                "key_b64": key_b64,
            }
        ],
        "folders": [],
    }
    client = _Client(_resp(body))
    listing = await mc.list_folder(client, "ROOT", "KEY")

    item = listing["files"][0]
    assert item["path"] == "etc", item["path"]
    for name in (item["name"], listing["name"]):
        assert "/" not in name and "\\" not in name, name
        assert name.strip(".") != "", name
