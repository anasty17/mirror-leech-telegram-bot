
from __future__ import annotations

import importlib
import random
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_DL_DIR = _ROOT / "bot" / "helper" / "mirror_leech_utils" / "download_utils"
_SU_DIR = _ROOT / "bot" / "helper" / "mirror_leech_utils" / "status_utils"

AES_KEY = bytes(range(16))
NONCE = bytes(range(32, 40))

_SEALED = "https://sealed.example/download?url=tok"

@pytest.fixture
def mega(monkeypatch):
    bot = ModuleType("bot")
    bot.__path__ = []

    class _Logger:
        def __getattr__(self, name):
            return lambda *args, **kwargs: None

    bot.LOGGER = _Logger()
    bot.task_dict = {}

    class _Lock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    bot.task_dict_lock = _Lock()

    core = ModuleType("bot.core")
    core.__path__ = []
    config_manager = ModuleType("bot.core.config_manager")

    config_manager.Config = type("Config", (), {})

    helper = ModuleType("bot.helper")
    helper.__path__ = []
    ext = ModuleType("bot.helper.ext_utils")
    ext.__path__ = []

    task_manager = ModuleType("bot.helper.ext_utils.task_manager")

    async def _no_duplicate(listener):
        return False, None

    async def _no_queue(listener, state="dl"):
        return False, None

    task_manager.stop_duplicate_check = _no_duplicate
    task_manager.check_running_tasks = _no_queue

    status_utils = ModuleType("bot.helper.ext_utils.status_utils")
    status_utils.MirrorStatus = SimpleNamespace(STATUS_DOWNLOAD="Download")
    status_utils.get_readable_file_size = lambda n: f"{n}B"
    status_utils.get_readable_time = lambda n: f"{n}s"

    exceptions = ModuleType("bot.helper.ext_utils.exceptions")

    class DirectDownloadLinkException(Exception):
        pass

    exceptions.DirectDownloadLinkException = DirectDownloadLinkException

    ml = ModuleType("bot.helper.mirror_leech_utils")
    ml.__path__ = []
    du = ModuleType("bot.helper.mirror_leech_utils.download_utils")
    du.__path__ = [str(_DL_DIR)]
    su = ModuleType("bot.helper.mirror_leech_utils.status_utils")
    su.__path__ = [str(_SU_DIR)]

    queue_status = ModuleType(
        "bot.helper.mirror_leech_utils.status_utils.queue_status"
    )
    queue_status.QueueStatus = object

    tg = ModuleType("bot.helper.telegram_helper")
    tg.__path__ = []
    message_utils = ModuleType("bot.helper.telegram_helper.message_utils")

    async def send_status_message(message):
        return None

    message_utils.send_status_message = send_status_message
    message_utils.sent = []

    async def send_message(message, text, *args, **kwargs):
        message_utils.sent.append(text)

    message_utils.send_message = send_message

    for name, module in {
        "bot": bot,
        "bot.core": core,
        "bot.core.config_manager": config_manager,
        "bot.helper": helper,
        "bot.helper.ext_utils": ext,
        "bot.helper.ext_utils.task_manager": task_manager,
        "bot.helper.ext_utils.status_utils": status_utils,
        "bot.helper.ext_utils.exceptions": exceptions,
        "bot.helper.mirror_leech_utils": ml,
        "bot.helper.mirror_leech_utils.download_utils": du,
        "bot.helper.mirror_leech_utils.status_utils": su,
        "bot.helper.mirror_leech_utils.status_utils.queue_status": queue_status,
        "bot.helper.telegram_helper": tg,
        "bot.helper.telegram_helper.message_utils": message_utils,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)

    for name in (
        "bot.helper.mirror_leech_utils.download_utils.mega_downloader",
        "bot.helper.mirror_leech_utils.download_utils.mega_client",
        "bot.helper.mirror_leech_utils.status_utils.mega_status",
    ):
        sys.modules.pop(name, None)

    return importlib.import_module(
        "bot.helper.mirror_leech_utils.download_utils.mega_downloader"
    )

class _Listener:
    def __init__(self):
        self.link = {"mega": {"kind": "file", "handle": "H", "key": "K"}}
        self.mid = 1
        self.multi = 1
        self.is_rss = False
        self.is_cancelled = False
        self.name = ""
        self.size = 0
        self.message = None
        self.errors = []

    async def on_download_start(self):
        return None

    async def on_download_complete(self):
        return None

    async def on_download_error(self, message, button=None):
        self.errors.append(message)

class _Response:
    """Mega's CDN takes the range as a /start-end suffix on the URL."""

    def __init__(self, body, rng, status=200):
        self.status_code = status
        start, end = 0, len(body) - 1
        if rng:
            first, _, last = rng.partition("-")
            start = int(first)
            if last:
                end = min(end, int(last))
        self._body = body[start : end + 1]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    _RAGGED = (1000, 4321, 16, 11_911, 7, 65_536, 333)

    async def aiter_bytes(self, size):
        at = 0
        step = 0
        while at < len(self._body):
            take = self._RAGGED[step % len(self._RAGGED)]
            chunk = self._body[at : at + min(take, size)]
            at += len(chunk)
            step += 1
            yield chunk

class _CDN:
    def __init__(self, body, statuses=()):
        self.body = body
        self._statuses = list(statuses)
        self.urls = []

    def stream(self, method, url, headers=None):
        base, _, rng = url.rpartition("/")
        assert re.fullmatch(r"\d+-\d+", rng), url
        self.urls.append(base)
        if self._statuses:
            return _Response(self.body, rng, status=self._statuses.pop(0))
        return _Response(self.body, rng)

    def get(self, url, headers=None):
        return self.stream("GET", url, headers)

async def _no_sleep(seconds):
    pass

def _vectors(mega):
    return sys.modules[
        "bot.helper.mirror_leech_utils.download_utils.mega_client"
    ]

def _ciphertext(mega, plain):
    mc = _vectors(mega)
    return mc.ctr_stream(AES_KEY, mc.counter_at(NONCE, 0)).update(plain)

def _item(size, cdn=_SEALED):
    return {
        "handle": "H",
        "name": "out.bin",
        "path": "",
        "size": size,
        "aes_key": AES_KEY,
        "nonce": NONCE,
        "cdn_url": cdn,
    }

async def test_single_span_file_decrypts_byte_for_byte(mega, tmp_path, monkeypatch):
    plain = bytes(range(256)) * 40
    cdn = _CDN(_ciphertext(mega, plain))
    downloader = mega.MegaDownloader(_Listener())
    monkeypatch.setattr(mega, "sleep", _no_sleep)

    dest = tmp_path / "out.bin"
    assert await downloader._download_file(
        cdn, _item(len(plain)), None, str(dest)
    ) is True

    assert dest.read_bytes() == plain
    assert downloader.processed_bytes == len(plain)

async def test_spans_reassemble_in_order_without_a_proxy_hop(
    mega, tmp_path, monkeypatch
):
    plain = random.Random(0).randbytes(40 * 1024 * 1024)
    cdn = _CDN(_ciphertext(mega, plain))
    downloader = mega.MegaDownloader(_Listener())
    monkeypatch.setattr(mega, "sleep", _no_sleep)

    dest = tmp_path / "big.bin"
    await downloader._download_file(cdn, _item(len(plain)), None, str(dest))

    assert len(cdn.urls) == 4
    assert dest.read_bytes() == plain
    assert all(url == _SEALED for url in cdn.urls)

async def test_expired_link_re_mints_once_and_keeps_the_bytes(
    mega, tmp_path, monkeypatch
):
    plain = bytes(range(256)) * 40
    cdn = _CDN(_ciphertext(mega, plain), statuses=(410,))
    calls = []

    async def fake_file_cdn(client, folder, handle):
        calls.append((folder, handle))
        return "https://sealed.example/fresh", len(plain)

    monkeypatch.setattr(mega, "file_cdn", fake_file_cdn)
    monkeypatch.setattr(mega, "sleep", _no_sleep)
    downloader = mega.MegaDownloader(_Listener())

    dest = tmp_path / "out.bin"
    await downloader._download_file(cdn, _item(len(plain)), "FOLDER", str(dest))

    assert dest.read_bytes() == plain
    assert calls == [("FOLDER", "H")]
    assert cdn.urls == [_SEALED, "https://sealed.example/fresh"]

async def test_expired_link_re_raises_when_the_budget_is_spent(
    mega, tmp_path, monkeypatch
):
    plain = bytes(range(256)) * 40
    cdn = _CDN(_ciphertext(mega, plain), statuses=(410, 410))
    calls = []

    async def fake_file_cdn(client, folder, handle):
        calls.append(handle)
        return "https://sealed.example/fresh", len(plain)

    monkeypatch.setattr(mega, "file_cdn", fake_file_cdn)
    monkeypatch.setattr(mega, "sleep", _no_sleep)
    monkeypatch.setattr(mega, "MAX_RESTARTS", 1)
    downloader = mega.MegaDownloader(_Listener())

    dest = tmp_path / "out.bin"
    with pytest.raises(mega._CdnExpired):
        await downloader._download_file(cdn, _item(len(plain)), "FOLDER", str(dest))

    assert calls == ["H"]

def test_spans_cover_the_file_without_gaps_or_overlap(mega):
    downloader = mega.MegaDownloader(None)
    for size in (1, 4095, 8 * 1024 * 1024, 40 * 1024 * 1024 + 7, 1 << 30):
        spans = downloader._spans(size)
        assert spans[0][0] == 0
        assert spans[-1][1] == size - 1
        for (_, prev_end), (next_start, _) in zip(spans, spans[1:]):
            assert next_start == prev_end + 1
            assert next_start % 16 == 0

def test_destination_never_leaves_the_task_dir(mega, tmp_path):
    base = str(tmp_path)
    for parts in (
        ("../../etc", "passwd"),
        ("..", ".."),
        ("/etc", "passwd"),
        ("a/b/../../../x", "f"),
    ):
        dest = mega.MegaDownloader._dest(base, *parts)
        assert dest == base or dest.startswith(base + "/"), dest
        assert set(dest.split("/")) & {".", ".."} == set(), dest

async def test_403_fails_fast_instead_of_retrying_the_same_url(
    mega, tmp_path, monkeypatch
):
    sleeps = []

    async def _sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(mega, "sleep", _sleep)
    cdn = _CDN(b"", statuses=(403,))
    downloader = mega.MegaDownloader(_Listener())

    with pytest.raises(mega._CdnForbidden):
        await downloader._download_file(
            cdn, _item(1024), "FOLDER", str(tmp_path / "out.bin")
        )

    assert cdn.urls == [_SEALED]
    assert sleeps == []

async def test_403_aborts_the_rest_of_the_folder(mega, tmp_path, monkeypatch):
    listener = _Listener()
    downloader = mega.MegaDownloader(listener)
    calls = []

    async def forbidden(client, item, folder, dest):
        calls.append(item["name"])
        raise mega._CdnForbidden("CDN answered HTTP 403")

    monkeypatch.setattr(downloader, "_download_file", forbidden)
    files = [
        {"handle": "A", "name": "a", "path": "", "size": 1, "cdn_url": _SEALED},
        {"handle": "B", "name": "b", "path": "", "size": 1, "cdn_url": _SEALED},
    ]

    await downloader._run(None, str(tmp_path), "FOLDER", files, False)

    assert calls == ["a"]
    assert listener.errors == ["Mega: CDN answered HTTP 403"]


async def test_509_quota_aborts_without_retrying(mega, tmp_path, monkeypatch):
    sleeps = []

    async def _sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(mega, "sleep", _sleep)
    cdn = _CDN(b"", statuses=(509,))
    downloader = mega.MegaDownloader(_Listener())

    with pytest.raises(mega._CdnForbidden, match="quota"):
        await downloader._download_file(
            cdn, _item(1024), "FOLDER", str(tmp_path / "out.bin")
        )
    assert sleeps == []


async def test_failed_files_are_reported_to_the_user(mega, tmp_path, monkeypatch):
    listener = _Listener()
    downloader = mega.MegaDownloader(listener)

    async def half(client, item, folder, dest):
        if item["name"] == "b":
            raise ConnectionError("boom")
        return True

    monkeypatch.setattr(downloader, "_download_file", half)
    files = [
        {"handle": "A", "name": "a", "path": "", "size": 1},
        {"handle": "B", "name": "b", "path": "", "size": 1},
    ]
    await downloader._run(None, str(tmp_path), "FOLDER", files, False)

    sent = sys.modules["bot.helper.telegram_helper.message_utils"].sent
    assert listener.errors == []
    assert len(sent) == 1 and "1 of 2" in sent[0] and "b (boom)" in sent[0]


async def test_restart_with_new_size_does_not_double_count(
    mega, tmp_path, monkeypatch
):
    plain = bytes(range(256)) * 40
    cdn = _CDN(_ciphertext(mega, plain), statuses=(200, 410))
    monkeypatch.setattr(mega, "sleep", _no_sleep)

    # first answer is cut short so the file restarts with the right size
    item = _item(len(plain) + 32)

    async def fake_file_cdn(client, folder, handle):
        return _SEALED, len(plain)

    monkeypatch.setattr(mega, "file_cdn", fake_file_cdn)
    downloader = mega.MegaDownloader(_Listener())
    dest = tmp_path / "out.bin"
    await downloader._download_file(cdn, item, "FOLDER", str(dest))

    assert dest.read_bytes() == plain
    assert downloader.processed_bytes == len(plain)


@pytest.mark.parametrize(
    "link,single",
    [
        ({"kind": "folder", "handle": "F", "key": "K"}, False),
        (
            {
                "kind": "folder",
                "handle": "F",
                "key": "K",
                "target": "X",
                "target_kind": "file",
            },
            True,
        ),
    ],
)
async def test_one_file_folder_keeps_its_folder(mega, monkeypatch, link, single):
    listener = _Listener()
    listener.link = {"mega": link}
    downloader = mega.MegaDownloader(listener)
    seen = {}

    async def fake_list(client, handle, key, target="", target_kind=""):
        name = "movie.mkv" if target_kind == "file" else "My Movie"
        return {
            "name": name,
            "files": [{"handle": "X", "name": "movie.mkv", "path": "", "size": 1}],
        }

    async def fake_run(client, path, folder_handle, files, is_single):
        seen["single"] = is_single

    monkeypatch.setattr(mega, "list_folder", fake_list)
    monkeypatch.setattr(downloader, "_run", fake_run)
    await downloader.add_download("/tmp/x")

    assert seen["single"] is single
