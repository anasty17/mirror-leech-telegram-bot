"""Tests for the BuzzHeavier uploader (upload_utils/buzzheavier_uploader.py).

The uploader is imported with a stubbed ``bot`` package, so the bot is not
started, and all HTTP goes to an in-memory fake of the BuzzHeavier API.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock

import httpx
import pytest

_ROOT = Path(__file__).resolve().parent.parent
_UPLOAD_UTILS = _ROOT / "bot" / "helper" / "mirror_leech_utils" / "upload_utils"
_MODULE = "bot.helper.mirror_leech_utils.upload_utils.buzzheavier_uploader"


def _package(name, path=None):
    module = ModuleType(name)
    module.__path__ = [str(path)] if path else []
    return module


@pytest.fixture
def bh(monkeypatch):
    """The real uploader module, loaded against stubbed bot dependencies."""
    config_manager = ModuleType("bot.core.config_manager")

    class Config:
        BUZZHEAVIER_ACCOUNT_ID = "owner-account"

    config_manager.Config = Config

    bot_utils = ModuleType("bot.helper.ext_utils.bot_utils")

    async def sync_to_async(func, *args, **kwargs):
        return func(*args, **kwargs)

    bot_utils.sync_to_async = sync_to_async

    files_utils = ModuleType("bot.helper.ext_utils.files_utils")
    files_utils.get_mime_type = lambda path: "application/octet-stream"

    stubs = {
        "bot": _package("bot"),
        "bot.core": _package("bot.core"),
        "bot.core.config_manager": config_manager,
        "bot.helper": _package("bot.helper"),
        "bot.helper.ext_utils": _package("bot.helper.ext_utils"),
        "bot.helper.ext_utils.bot_utils": bot_utils,
        "bot.helper.ext_utils.files_utils": files_utils,
        "bot.helper.mirror_leech_utils": _package("bot.helper.mirror_leech_utils"),
        "bot.helper.mirror_leech_utils.upload_utils": _package(
            "bot.helper.mirror_leech_utils.upload_utils", _UPLOAD_UTILS
        ),
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delitem(sys.modules, _MODULE, raising=False)

    yield importlib.import_module(_MODULE)

    # don't leave the stub-backed copy behind for other test files
    sys.modules.pop(_MODULE, None)


class FakeBuzzHeavier:
    """In-memory BuzzHeavier API: folders by id, files uploaded with PUT."""

    ROOT = "ROOT"

    def __init__(self):
        self.folders = {self.ROOT: {"name": "", "parent": None}}
        self.files = {}  # id -> (parent id, name, bytes)
        self.fail_names = set()  # files answered with HTTP 500
        self.auth = set()  # Authorization headers seen
        self.on_put = None  # called with the file name when a file arrives
        self._next = 0

    def _new_id(self, prefix):
        self._next += 1
        return f"{prefix}{self._next}"

    def handler(self, request):
        self.auth.add(request.headers.get("Authorization"))
        host, path, method = request.url.host, request.url.path, request.method

        if host == "buzzheavier.com" and path == "/api/fs" and method == "GET":
            return httpx.Response(200, json={"data": {"id": self.ROOT}})

        if host == "buzzheavier.com" and path.startswith("/api/fs/"):
            parent = path.rsplit("/", 1)[-1]
            if parent not in self.folders:
                return httpx.Response(404, json={"error": "no such folder"})
            if method == "POST":
                name = json.loads(request.content)["name"]
                if any(
                    f["parent"] == parent and f["name"] == name
                    for f in self.folders.values()
                ):
                    return httpx.Response(409, json={"error": "already exists"})
                folder_id = self._new_id("D")
                self.folders[folder_id] = {"name": name, "parent": parent}
                return httpx.Response(201, json={"data": {"id": folder_id}})
            if method == "GET":
                children = [
                    {"id": fid, "name": f["name"], "isDirectory": True}
                    for fid, f in self.folders.items()
                    if f["parent"] == parent
                ]
                return httpx.Response(200, json={"data": {"children": children}})

        if host == "w.buzzheavier.com" and method == "PUT":
            parent, name = path.strip("/").split("/", 1)
            if self.on_put:
                self.on_put(name)
            if name in self.fail_names:
                return httpx.Response(500, text="storage error")
            if parent not in self.folders:
                return httpx.Response(404, text="no such folder")
            file_id = self._new_id("F")
            self.files[file_id] = (parent, name, request.content)
            return httpx.Response(201, json={"data": {"id": file_id}})

        return httpx.Response(404, text=f"unexpected {method} {request.url}")

    def folder_path(self, folder_id):
        parts = []
        while folder_id and folder_id != self.ROOT:
            folder = self.folders[folder_id]
            parts.append(folder["name"])
            folder_id = folder["parent"]
        return "/".join(reversed(parts))

    def tree(self):
        """Uploaded files as paths from the account root."""
        return sorted(
            "/".join(p for p in (self.folder_path(parent), name) if p)
            for parent, name, _ in self.files.values()
        )


@pytest.fixture
def server(bh, monkeypatch):
    fake = FakeBuzzHeavier()
    real_client = httpx.AsyncClient

    def client(**kwargs):
        kwargs.pop("limits", None)
        return real_client(transport=httpx.MockTransport(fake.handler), **kwargs)

    monkeypatch.setattr(bh, "AsyncClient", client)
    return fake


class _Listener:
    def __init__(self, up_dest="bh", user_dict=None, cancel_after=None):
        self.up_dest = up_dest
        self.user_dict = user_dict or {}
        self.name = "task"
        self.on_upload_complete = AsyncMock()
        self.on_upload_error = AsyncMock()
        # cancel_after=N: is_cancelled turns True after N checks (mid-upload)
        self._cancel_after = cancel_after
        self._checks = 0
        self._cancelled = False

    @property
    def is_cancelled(self):
        self._checks += 1
        if self._cancel_after is not None and self._checks > self._cancel_after:
            return True
        return self._cancelled

    @is_cancelled.setter
    def is_cancelled(self, value):
        self._cancelled = value


# destination parsing. up_dest reaches the uploader as "", ID, bh, bh:ID, or
# any of them after "mt:" (own account); DEFAULT_UPLOAD bh passes a bare ID


MY = {"BUZZHEAVIER_ACCOUNT_ID": "my-account", "BUZZHEAVIER_FOLDER_ID": "MINE"}


@pytest.mark.parametrize(
    "up_dest,user_dict,account,folder",
    [
        ("", {}, "owner-account", ""),
        ("bh", {}, "owner-account", ""),
        ("bh:FOLDER1", {}, "owner-account", "FOLDER1"),
        ("FOLDER0", {}, "owner-account", "FOLDER0"),
        ("mt:bh", MY, "my-account", "MINE"),
        ("mt:bh:FOLDER2", MY, "my-account", "FOLDER2"),
        ("mt:FOLDER3", MY, "my-account", "FOLDER3"),
        ("mt:bh", {"BUZZHEAVIER_ACCOUNT_ID": "my-account"}, "my-account", ""),
        # an id may itself start with "bh"
        ("bhX1", {}, "owner-account", "bhX1"),
        ("bh:bhX1", {}, "owner-account", "bhX1"),
        ("mt:bhX2", MY, "my-account", "bhX2"),
        ("mt:bh:bhX2", MY, "my-account", "bhX2"),
        (
            "mt:bh",
            {"BUZZHEAVIER_ACCOUNT_ID": "my-account", "BUZZHEAVIER_FOLDER_ID": "bhX3"},
            "my-account",
            "bhX3",
        ),
    ],
)
def test_destination_parsing(bh, tmp_path, up_dest, user_dict, account, folder):
    listener = _Listener(up_dest, user_dict)
    uploader = bh.BuzzHeavierUploader(listener, str(tmp_path))
    assert uploader._account_id == account
    assert listener.up_dest == folder


def test_my_token_without_user_account_is_refused(bh, tmp_path):
    with pytest.raises(ValueError, match="BUZZHEAVIER_ACCOUNT_ID"):
        bh.BuzzHeavierUploader(_Listener("mt:bh:F"), str(tmp_path))


# uploads


async def test_single_file_goes_to_the_account_root(bh, server, tmp_path):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"x" * 3000)
    listener = _Listener("bh")
    uploader = bh.BuzzHeavierUploader(listener, str(video))

    await uploader.upload()

    listener.on_upload_error.assert_not_awaited()
    link, files, folders, mime = listener.on_upload_complete.await_args.args
    (file_id,) = server.files
    assert link == f"https://buzzheavier.com/{file_id}"
    assert (files, folders, mime) == (1, 0, "application/octet-stream")
    assert server.files[file_id] == ("ROOT", "movie.mkv", b"x" * 3000)
    assert server.auth == {"Bearer owner-account"}
    assert uploader.processed_bytes == 3000
    assert listener.failed_files == 0


async def test_single_file_into_a_given_folder(bh, server, tmp_path):
    server.folders["F9"] = {"name": "Movies", "parent": "ROOT"}
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"x")
    listener = _Listener("bh:F9")

    await bh.BuzzHeavierUploader(listener, str(video)).upload()

    assert server.tree() == ["Movies/movie.mkv"]


async def test_own_account_goes_to_the_users_folder(bh, server, tmp_path):
    server.folders["MINE"] = {"name": "Mine", "parent": "ROOT"}
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"x")
    listener = _Listener("mt:bh", MY)

    await bh.BuzzHeavierUploader(listener, str(video)).upload()

    assert server.tree() == ["Mine/movie.mkv"]
    assert server.auth == {"Bearer my-account"}


@pytest.mark.parametrize("name", ["Movie #1.mkv", "what?.mkv", "100% done.mkv"])
async def test_file_name_is_kept_whole(bh, server, tmp_path, name):
    video = tmp_path / name
    video.write_bytes(b"x")
    listener = _Listener("bh")

    await bh.BuzzHeavierUploader(listener, str(video)).upload()

    listener.on_upload_error.assert_not_awaited()
    assert server.tree() == [name]


@pytest.mark.parametrize("trailing_slash", [False, True])
async def test_folder_keeps_its_structure(bh, server, tmp_path, trailing_slash):
    root = tmp_path / "Show"
    for rel in ("ep0.mkv", "S1/ep1.mkv", "S1/extras/bts.mkv", "S2/ep2.mkv"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"v")
    listener = _Listener("bh")
    path = f"{root}/" if trailing_slash else str(root)

    await bh.BuzzHeavierUploader(listener, path).upload()

    listener.on_upload_error.assert_not_awaited()
    # S2 is a sibling of S1, not a folder inside it
    assert server.tree() == [
        "Show/S1/ep1.mkv",
        "Show/S1/extras/bts.mkv",
        "Show/S2/ep2.mkv",
        "Show/ep0.mkv",
    ]
    link, files, folders, mime = listener.on_upload_complete.await_args.args
    show_id = next(i for i, f in server.folders.items() if f["name"] == "Show")
    assert link == f"https://buzzheavier.com/{show_id}"
    assert (files, folders, mime) == (4, 3, "Folder")


async def test_existing_folder_is_reused(bh, server, tmp_path):
    server.folders["OLD"] = {"name": "Show", "parent": "ROOT"}
    root = tmp_path / "Show"
    root.mkdir()
    (root / "ep.mkv").write_bytes(b"v")
    listener = _Listener("bh")

    await bh.BuzzHeavierUploader(listener, str(root)).upload()

    assert [f["name"] for f in server.folders.values()].count("Show") == 1
    assert server.tree() == ["Show/ep.mkv"]
    assert listener.on_upload_complete.await_args.args[0].endswith("/OLD")


async def test_failed_file_in_folder_is_counted_not_fatal(bh, server, tmp_path):
    root = tmp_path / "Show"
    root.mkdir()
    for name in ("a.mkv", "b.mkv", "c.mkv"):
        (root / name).write_bytes(b"v")
    server.fail_names = {"b.mkv"}
    listener = _Listener("bh")

    await bh.BuzzHeavierUploader(listener, str(root)).upload()

    assert server.tree() == ["Show/a.mkv", "Show/c.mkv"]
    listener.on_upload_error.assert_not_awaited()
    assert listener.on_upload_complete.await_args.args[1] == 2
    # read by the watch folder to keep the original of a partial upload
    assert listener.failed_files == 1


async def test_folder_where_every_file_failed_is_an_error(bh, server, tmp_path):
    root = tmp_path / "Show"
    root.mkdir()
    (root / "a.mkv").write_bytes(b"v")
    server.fail_names = {"a.mkv"}
    listener = _Listener("bh")

    await bh.BuzzHeavierUploader(listener, str(root)).upload()

    listener.on_upload_complete.assert_not_awaited()
    (error,) = listener.on_upload_error.await_args.args
    assert "unable to upload" in error and "storage error" in error


async def test_empty_folder_is_an_error(bh, server, tmp_path):
    root = tmp_path / "Show"
    (root / "empty").mkdir(parents=True)
    listener = _Listener("bh")

    await bh.BuzzHeavierUploader(listener, str(root)).upload()

    listener.on_upload_complete.assert_not_awaited()
    listener.on_upload_error.assert_awaited_once_with("No files were found to upload")


async def test_server_error_on_single_file_reports_upload_error(
    bh, server, tmp_path
):
    video = tmp_path / "movie.mkv"
    video.write_bytes(b"x")
    server.fail_names = {"movie.mkv"}
    listener = _Listener("bh")

    await bh.BuzzHeavierUploader(listener, str(video)).upload()

    listener.on_upload_complete.assert_not_awaited()
    (error,) = listener.on_upload_error.await_args.args
    assert "Upload failed" in error


# cancelling


async def test_cancel_mid_stream_stops_quietly(bh, server, tmp_path):
    video = tmp_path / "big.mkv"
    video.write_bytes(b"x" * (3 * 512 * 1024))  # three 512 KiB chunks
    listener = _Listener("bh", cancel_after=1)
    uploader = bh.BuzzHeavierUploader(listener, str(video))

    await uploader.upload()

    assert server.files == {}
    listener.on_upload_complete.assert_not_awaited()
    listener.on_upload_error.assert_not_awaited()


async def test_cancel_while_the_last_file_fails_adds_no_error(bh, server, tmp_path):
    root = tmp_path / "Show"
    root.mkdir()
    (root / "a.mkv").write_bytes(b"v")
    server.fail_names = {"a.mkv"}
    listener = _Listener("bh")
    # Cancel is pressed while the file is going up
    server.on_put = lambda name: setattr(listener, "is_cancelled", True)

    await bh.BuzzHeavierUploader(listener, str(root)).upload()

    # cancel_task already reported the stop; no "unable to upload" after it
    listener.on_upload_error.assert_not_awaited()
    listener.on_upload_complete.assert_not_awaited()


async def test_cancel_task_used_by_the_cancel_button(bh, tmp_path):
    listener = _Listener("bh")
    uploader = bh.BuzzHeavierUploader(listener, str(tmp_path))

    await uploader.cancel_task()

    assert listener.is_cancelled is True
    listener.on_upload_error.assert_awaited_once_with("your upload has been stopped!")


def test_status_interface(bh, tmp_path):
    uploader = bh.BuzzHeavierUploader(_Listener("bh"), str(tmp_path))
    # read by BuzzHeavierStatus
    assert uploader.processed_bytes == 0
    assert uploader.speed == 0
