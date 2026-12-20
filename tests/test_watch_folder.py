"""Tests for the watch folder scanning rules."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "bot"
    / "helper"
    / "ext_utils"
    / "watch_folder.py"
)


def _load():
    # Loaded by path: importing the bot package starts uvloop/pyrogram side effects.
    spec = importlib.util.spec_from_file_location("watch_folder_rules", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rules = _load()


def test_is_candidate_filters_partials_and_hidden():
    assert rules.is_candidate("movie.mkv")
    assert rules.is_candidate("release folder")
    for name in [
        "",
        ".hidden",
        "movie.mkv.part",
        "x.aria2",
        "x.!qB",
        "_failed",
        "_processing",
    ]:
        assert not rules.is_candidate(name), name


def test_scan_state_waits_for_settle():
    entries = [("/w/new.mkv", 100, 1000.0)]
    ready, seen = rules.scan_state(entries, {}, settle=30, now=1010.0)
    assert ready == []
    assert seen == {"/w/new.mkv": [100, 1010.0]}


def test_scan_state_picks_settled_entry_and_forgets_it():
    seen = {"/w/new.mkv": [100, 1000.0]}
    entries = [("/w/new.mkv", 100, 1000.0)]
    ready, seen = rules.scan_state(entries, seen, settle=30, now=1040.0)
    assert ready == ["/w/new.mkv"]
    assert seen == {}


def test_scan_state_resets_on_growing_file():
    seen = {"/w/new.mkv": [100, 1000.0]}
    entries = [("/w/new.mkv", 200, 1000.0)]
    ready, seen = rules.scan_state(entries, seen, settle=30, now=1100.0)
    assert ready == []
    assert seen["/w/new.mkv"] == [200, 1100.0]

_ROOT = Path(__file__).resolve().parent.parent


def test_watch_folder_is_wired_into_startup():
    import ast

    service = ast.parse((_ROOT / "bot" / "modules" / "watch_folder.py").read_text("utf-8"))
    defs = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    names = {n.name for n in ast.walk(service) if isinstance(n, defs)}
    assert {"start_watch_folder", "scan_watch_folder", "WatchListener", "WatchMessage"} <= names

    main_src = ast.parse((_ROOT / "bot" / "__main__.py").read_text("utf-8"))
    calls = {
        n.func.id
        for n in ast.walk(main_src)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    }
    assert "start_watch_folder" in calls


def test_tree_stat_sees_a_file_growing_deep_inside_a_folder(tmp_path):
    import os

    deep = tmp_path / "release" / "sub"
    deep.mkdir(parents=True)
    video = deep / "video.mkv"
    video.write_bytes(b"x" * 100)
    os.utime(tmp_path / "release", (1000, 1000))
    os.utime(deep, (1000, 1000))
    os.utime(video, (2000, 2000))

    size, mtime = rules.tree_stat(str(tmp_path / "release"))
    assert size == 100 and mtime == 2000

    with video.open("ab") as f:  # still being copied
        f.write(b"y" * 50)
    assert rules.tree_stat(str(tmp_path / "release"))[0] == 150


def test_scan_folder_skips_symlinks_reserved_and_partials(tmp_path):
    (tmp_path / "movie.mkv").write_bytes(b"1")
    (tmp_path / "movie2.mkv.part").write_bytes(b"1")
    (tmp_path / "_failed").mkdir()
    (tmp_path / "_processing").mkdir()
    (tmp_path / "link").symlink_to("/etc")
    names = sorted(
        p.rsplit("/", 1)[-1] for p, _, _ in rules.scan_folder(str(tmp_path))
    )
    assert names == ["movie.mkv"]


def test_unique_path_and_move_unique_never_overwrite(tmp_path):
    failed = tmp_path / "_failed"
    failed.mkdir()
    (failed / "a.mkv").write_text("old")
    (failed / "dir").mkdir()

    assert rules.unique_path(str(failed), "a.mkv").endswith("a (2).mkv")
    assert rules.unique_path(str(failed), "dir").endswith("dir (2)")
    assert rules.unique_path(str(failed), "new.mkv").endswith("new.mkv")

    src = tmp_path / "a.mkv"
    src.write_text("new")
    moved = rules.move_unique(str(src), str(failed))
    assert (failed / "a.mkv").read_text() == "old"
    assert Path(moved).read_text() == "new"

    src_dir = tmp_path / "dir"
    src_dir.mkdir()
    (src_dir / "f").write_text("x")
    moved = rules.move_unique(str(src_dir), str(failed))
    assert moved.endswith("dir (2)") and (Path(moved) / "f").exists()
    assert list((failed / "dir").iterdir()) == []


def test_link_or_copy_keeps_the_original(tmp_path):
    import os

    src = tmp_path / "held"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f.bin").write_bytes(b"data")
    (src / "escape").symlink_to("/etc")

    dst = tmp_path / "task" / "held"
    dst.parent.mkdir()
    rules.link_or_copy(str(src), str(dst))

    assert (dst / "sub" / "f.bin").read_bytes() == b"data"
    assert not (dst / "escape").exists()
    # same disk: hard link, no extra space
    assert os.stat(dst / "sub" / "f.bin").st_ino == os.stat(src / "sub" / "f.bin").st_ino

    # the task deleting its copy must not touch the original
    import shutil

    shutil.rmtree(dst)
    assert (src / "sub" / "f.bin").read_bytes() == b"data"

    single = tmp_path / "one.mkv"
    single.write_bytes(b"1")
    rules.link_or_copy(str(single), str(tmp_path / "task" / "one.mkv"))
    assert (tmp_path / "task" / "one.mkv").read_bytes() == b"1"
