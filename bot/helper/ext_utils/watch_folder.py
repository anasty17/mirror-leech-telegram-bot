"""Pure helpers for the watch folder service.

The watch folder lets files dropped into a local directory be mirrored or
leeched by the bot without a Telegram command. The scanning rules live here
(stdlib only) so they can be tested without starting the bot.
"""

from os import link, lstat, makedirs, path as ospath, scandir, walk
from shutil import copy2, copytree, move

SKIP_SUFFIXES = (".part", ".aria2", ".crdownload", ".tmp", ".!qb", ".opdownload")
FAILED_DIR = "_failed"
PROCESSING_DIR = "_processing"
RESERVED_DIRS = {FAILED_DIR, PROCESSING_DIR}


def is_candidate(name: str) -> bool:
    """Return True when a dropped entry should be picked up by the watcher."""
    if not name or name.startswith("."):
        return False
    lower = name.lower()
    if lower in RESERVED_DIRS:
        return False
    return not lower.endswith(SKIP_SUFFIXES)


def tree_stat(path):
    """(total size, newest mtime) of a file or of everything inside a folder.

    A folder's own size/mtime does not change while a file deep inside it is
    still growing, so folders are measured by their content.
    """
    st = lstat(path)
    if not ospath.isdir(path) or ospath.islink(path):
        return st.st_size, st.st_mtime
    size, mtime = 0, st.st_mtime
    for root, dirs, files in walk(path):
        for name in dirs + files:
            try:
                child = lstat(ospath.join(root, name))
            except OSError:
                continue
            mtime = max(mtime, child.st_mtime)
            if name in files:
                size += child.st_size
    return size, mtime


def scan_folder(folder):
    """List (path, size, mtime) of the candidate entries in `folder`.
    Symlinks are skipped: they could point anywhere on the server."""
    entries = []
    with scandir(folder) as it:
        for entry in it:
            if not is_candidate(entry.name) or entry.is_symlink():
                continue
            try:
                size, mtime = tree_stat(entry.path)
            except OSError:
                continue
            entries.append((entry.path, size, mtime))
    return entries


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


def unique_path(folder, name):
    """`folder/name`, or `folder/name (2).ext` ... when that already exists."""
    target = ospath.join(folder, name)
    if not ospath.lexists(target):
        return target
    stem, ext = ospath.splitext(name)
    if ospath.isdir(target) or not ext:
        stem, ext = name, ""
    n = 2
    while ospath.lexists(target := ospath.join(folder, f"{stem} ({n}){ext}")):
        n += 1
    return target


def move_unique(source, folder):
    """Move `source` into `folder` without overwriting anything there."""
    makedirs(folder, exist_ok=True)
    target = unique_path(folder, ospath.basename(source.rstrip("/\\")))
    move(source, target)
    return target


def _link_or_copy_file(src, dst):
    try:
        link(src, dst)
    except OSError:
        # other filesystem (EXDEV) or one without hard links
        copy2(src, dst)


def _skip_symlinks(root, names):
    return [n for n in names if ospath.islink(ospath.join(root, n))]


def link_or_copy(src, dst):
    """Give the task its own copy of `src` without touching `src`.

    Hard links cost no space or time on the same filesystem; elsewhere the
    data is copied. Symlinks inside folders are left out.
    """
    if ospath.isdir(src):
        copytree(
            src, dst, copy_function=_link_or_copy_file, ignore=_skip_symlinks
        )
    else:
        _link_or_copy_file(src, dst)
