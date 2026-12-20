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
    """Fake Mega API: records (params, commands) and pops canned replies."""

    def __init__(self, *responses):
        self.calls = []
        self._responses = list(responses)

    async def post(self, url, params=None, json=None):
        assert url == mc.API_URL
        self.calls.append((dict(params or {}), json))
        return self._responses.pop(0)

@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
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


def _enc_attrs(attrs, aes_key):
    from json import dumps

    plain = b"MEGA" + dumps(attrs).encode()
    plain += b"\0" * (-len(plain) % 16)
    enc = Cipher(algorithms.AES(aes_key), modes.CBC(bytes(16))).encryptor()
    return mc.b64url_encode(enc.update(plain) + enc.finalize())


def _enc_key(raw, master):
    enc = Cipher(algorithms.AES(master), modes.ECB()).encryptor()
    return mc.b64url_encode(enc.update(raw) + enc.finalize())


FILE_RAW = bytes(range(32))
FILE_AES = bytes(a ^ b for a, b in zip(FILE_RAW[:16], FILE_RAW[16:]))
MASTER = bytes(range(100, 116))


def _file_node(handle, parent, name, size, raw=FILE_RAW):
    aes = bytes(a ^ b for a, b in zip(raw[:16], raw[16:]))
    return {
        "h": handle,
        "p": parent,
        "t": 0,
        "s": size,
        "a": _enc_attrs({"n": name}, aes),
        "k": f"ROOT:{_enc_key(raw, MASTER)}",
    }


def _folder_node(handle, parent, name):
    raw = bytes(range(200, 216)) if handle != "ROOT" else MASTER
    return {
        "h": handle,
        "p": parent,
        "t": 1,
        "a": _enc_attrs({"n": name}, raw),
        "k": f"ROOT:{_enc_key(raw, MASTER)}",
    }


def _tree():
    return [
        _folder_node("ROOT", "OWNER", "Share"),
        _file_node("A", "ROOT", "a.mkv", 1),
        _folder_node("SUB", "ROOT", "Sub"),
        _file_node("B", "SUB", "b.mkv", 2),
        _folder_node("DEEP", "SUB", "Deep"),
        _file_node("C", "DEEP", "c.mkv", 3),
    ]


def test_decrypt_attrs_round_trip_and_wrong_key():
    at = _enc_attrs({"n": "movie.mkv"}, FILE_AES)
    assert mc.decrypt_attrs(at, FILE_AES) == {"n": "movie.mkv"}
    with pytest.raises(mc.MegaApiError):
        mc.decrypt_attrs(at, bytes(16))


def test_resolve_link_builds_file_request_and_decrypts_name():
    client = _Client(
        _resp(
            [
                {
                    "s": 1024,
                    "at": _enc_attrs({"n": "movie.mkv"}, FILE_AES),
                    "g": "https://gfs.userstorage.mega.co.nz/dl/x",
                }
            ]
        )
    )
    body = asyncio.run(
        mc.resolve_link(client, "file", "H1", mc.b64url_encode(FILE_RAW))
    )

    params, commands = client.calls[0]
    assert "n" not in params
    assert commands == [{"a": "g", "g": 1, "ssl": 2, "p": "H1"}]
    # the key must never be sent to Mega
    assert mc.b64url_encode(FILE_RAW) not in str(client.calls)
    item = body["files"][0]
    assert body["name"] == item["name"] == "movie.mkv"
    assert item["size"] == 1024
    assert item["cdn_url"] == "https://gfs.userstorage.mega.co.nz/dl/x"
    assert item["aes_key"] == FILE_AES and item["nonce"] == FILE_RAW[16:24]


def test_resolve_link_rejects_short_key():
    with pytest.raises(mc.MegaApiError):
        asyncio.run(mc.resolve_link(_Client(), "file", "H", "c2hvcnQ"))


def test_list_folder_builds_request_and_paths():
    client = _Client(_resp([{"f": _tree()}]))
    listed = asyncio.run(mc.list_folder(client, "ROOT", mc.b64url_encode(MASTER)))

    params, commands = client.calls[0]
    assert params["n"] == "ROOT"
    assert commands == [{"a": "f", "c": 1, "r": 1, "ca": 1}]
    assert listed["name"] == "Share"
    assert [(f["handle"], f["path"]) for f in listed["files"]] == [
        ("A", ""),
        ("B", "Sub"),
        ("C", "Sub/Deep"),
    ]
    assert listed["files"][0]["aes_key"] == FILE_AES


def test_list_folder_filters_target_folder():
    client = _Client(_resp([{"f": _tree()}]))
    listed = asyncio.run(
        mc.list_folder(client, "ROOT", mc.b64url_encode(MASTER), target="SUB")
    )
    assert [(f["handle"], f["path"]) for f in listed["files"]] == [
        ("B", ""),
        ("C", "Deep"),
    ]
    assert listed["name"] == "Sub"


def test_list_folder_target_file_branch():
    client = _Client(_resp([{"f": _tree()}]))
    listed = asyncio.run(
        mc.list_folder(
            client, "ROOT", mc.b64url_encode(MASTER), target="B", target_kind="file"
        )
    )
    assert [f["handle"] for f in listed["files"]] == ["B"]
    assert listed["name"] == "b.mkv"


def test_list_folder_wrong_key_fails():
    client = _Client(_resp([{"f": _tree()}]))
    with pytest.raises(mc.MegaApiError):
        asyncio.run(mc.list_folder(client, "ROOT", mc.b64url_encode(bytes(16))))


def test_file_cdn_builds_download_request():
    client = _Client(_resp([{"g": "https://gfs.example/dl", "s": 42}]))
    cdn_url, size = asyncio.run(mc.file_cdn(client, "FOLDER", "FILE"))

    params, commands = client.calls[0]
    assert params["n"] == "FOLDER"
    assert commands == [{"a": "g", "g": 1, "ssl": 2, "n": "FILE"}]
    assert (cdn_url, size) == ("https://gfs.example/dl", 42)


def test_file_cdn_without_url_raises():
    client = _Client(_resp([{"s": 1}]))
    with pytest.raises(mc.MegaApiError):
        asyncio.run(mc.file_cdn(client, "F", "X"))


def test_retry_codes_then_success_and_hard_failure():
    client = _Client(
        _resp({}, status=500),
        _resp(-3),
        _resp([-18]),
        _resp([{"g": "https://gfs.example/dl", "s": 1}]),
    )
    assert asyncio.run(mc.file_cdn(client, "F", "X"))[0] == "https://gfs.example/dl"
    assert len(client.calls) == 4

    client = _Client(_resp([-9]))
    with pytest.raises(mc.MegaApiError, match="not found"):
        asyncio.run(mc.file_cdn(client, "F", "X"))
    assert len(client.calls) == 1


def test_quota_error_is_its_own_type():
    client = _Client(_resp([{"e": -17}]))
    with pytest.raises(mc.MegaQuotaError):
        asyncio.run(mc.file_cdn(client, "F", "X"))


async def test_share_names_cannot_escape_the_task_dir():
    tree = [
        _folder_node("ROOT", "OWNER", "../Escape"),
        _folder_node("SUB", "ROOT", ".."),
        _file_node("H1", "SUB", "../../evil.bin", 10),
    ]
    listing = await mc.list_folder(
        _Client(_resp([{"f": tree}])), "ROOT", mc.b64url_encode(MASTER)
    )
    item = listing["files"][0]
    for name in (item["name"], listing["name"], *item["path"].split("/")):
        assert "/" not in name and "\\" not in name, name
        assert name.strip(".") != "", name


def _password_link(node_type, handle_raw, key, password, algorithm=2):
    import hashlib
    import hmac
    import os

    salt = os.urandom(32)
    derived = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 100000, 64)
    enc_key = bytes(a ^ b for a, b in zip(key, derived[: len(key)]))
    signed = bytes([algorithm, node_type]) + handle_raw + salt + enc_key
    if algorithm == 1:
        mac = hmac.new(signed, derived[32:], hashlib.sha256).digest()
    else:
        mac = hmac.new(derived[32:], signed, hashlib.sha256).digest()
    return f"https://mega.nz/#P!{mc.b64url_encode(signed + mac)}"


@pytest.mark.parametrize("algorithm", [1, 2])
def test_password_file_link_decrypts_with_right_password(algorithm):
    handle = bytes(range(6))
    link = _password_link(1, handle, FILE_RAW, "s3cret pw", algorithm)
    assert mc.parse_mega_link(link, "s3cret pw") == {
        "kind": "file",
        "handle": mc.b64url_encode(handle),
        "key": mc.b64url_encode(FILE_RAW),
    }


def test_password_folder_link_and_errors():
    link = _password_link(0, b"abcdef", MASTER, "pw")
    parsed = mc.parse_mega_link(link, "pw")
    assert parsed["kind"] == "folder"
    assert mc.b64url_decode(parsed["key"]) == MASTER

    with pytest.raises(DirectDownloadLinkException, match="Wrong password"):
        mc.parse_mega_link(link, "nope")
    with pytest.raises(DirectDownloadLinkException, match="requires a password"):
        mc.parse_mega_link(link)
