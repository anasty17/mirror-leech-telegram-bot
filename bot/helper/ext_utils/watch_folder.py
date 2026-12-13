"""Pure helpers for the watch folder service.

The watch folder lets files dropped into a local directory be mirrored or
leeched by the bot without a Telegram command. The scanning rules live here
(dependency free) so they can be tested without starting the bot.
"""

from os import path as ospath

SKIP_SUFFIXES = (".part", ".aria2", ".crdownload", ".tmp", ".!qb", ".opdownload")
RESERVED_DIRS = {"_failed", "_processing"}


def is_candidate(name: str) -> bool:
    """Return True when a dropped entry should be picked up by the watcher."""
    if not name or name.startswith("."):
        return False
    lower = name.lower()
    if lower in RESERVED_DIRS:
        return False
    return not lower.endswith(SKIP_SUFFIXES)


def scan_state(entries, seen, settle, now):
    """Decide which dropped entries are safe to process.

    entries: iterable of (path, size, mtime)
    seen:    {path: [size, since]} from the previous scan
    settle:  seconds a path must stay unchanged before it is picked up
    Returns (ready_paths, new_seen); ready paths are removed from new_seen.
    """
    ready = []
    current = {}
    for path, size, mtime in entries:
        if not is_candidate(ospath.basename(path)):
            continue
        previous = seen.get(path)
        if previous and previous[0] == size:
            since = previous[1]
        else:
            since = now
        if now - since >= settle and now - mtime >= settle:
            ready.append(path)
            continue
        current[path] = [size, since]
    return ready, current
