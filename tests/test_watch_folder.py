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
