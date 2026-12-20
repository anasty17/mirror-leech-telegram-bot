"""Watch folder service: mirror/leech files dropped into a local folder."""

from asyncio import create_task, to_thread
from json import dump, load
from itertools import count
from os import makedirs, path as ospath, remove, scandir
from shutil import rmtree
from time import time
from types import SimpleNamespace

from .. import LOGGER, scheduler, task_dict, task_dict_lock
from ..core.config_manager import Config
from ..helper.ext_utils.files_utils import get_path_size
from ..helper.ext_utils.watch_folder import (
    FAILED_DIR,
    PROCESSING_DIR,
    link_or_copy,
    move_unique,
    scan_folder,
    scan_state,
)
from ..helper.mirror_leech_utils.status_utils.queue_status import QueueStatus
from .mirror_leech import Mirror

# Flow: WATCH_FOLDER/x -> WATCH_FOLDER/_processing/x (rename, same disk)
#   -> hard link / copy into the task dir -> upload
#   -> success: delete _processing/x | failure: move it to _failed/
# The task dir lives in DOWNLOAD_DIR, which is wiped on every start, so the
# original must stay in the watch folder until the upload is done.

_MIDS = count(9_000_000_000)
_SEEN = {}
_RUNNING = set()
# keeps running tasks referenced so they can't be garbage collected
_TASKS = set()
# an entry interrupted by this many restarts is moved to _failed
MAX_INTERRUPTED = 3


def _sub_dir(name):
    return ospath.join(Config.WATCH_FOLDER, name)


def _attempts_file():
    return ospath.join(_sub_dir(PROCESSING_DIR), ".attempts.json")


def _load_attempts():
    try:
        with open(_attempts_file()) as f:
            data = load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_attempts(data):
    try:
        makedirs(_sub_dir(PROCESSING_DIR), exist_ok=True)
        with open(_attempts_file(), "w") as f:
            dump(data, f)
    except OSError as e:
        LOGGER.error(f"Watch folder cannot save restart counts: {e}")


def _rename_attempts(old, new):
    attempts = _load_attempts()
    if (n := attempts.pop(old, None)) is not None:
        if new:
            attempts[new] = n
        _save_attempts(attempts)


def _delete(path):
    if ospath.isdir(path) and not ospath.islink(path):
        rmtree(path, ignore_errors=True)
    elif ospath.lexists(path):
        remove(path)


class WatchMessage:
    """Minimal pyrogram Message stand-in so TaskListener can report progress."""

    def __init__(self, mid, chat_id, text="/mirror"):
        self.id = mid
        self.text = text
        self.chat = SimpleNamespace(id=chat_id, type=SimpleNamespace(name="PRIVATE"))
        self.from_user = SimpleNamespace(
            id=Config.OWNER_ID, username="", title="WatchFolder"
        )
        self.sender_chat = None
        self.reply_to_message_id = None
        self.link = f"watch/{mid}"

    async def _send(self, text, buttons=None):
        from ..core.telegram_manager import TgClient

        if not text:
            return None
        try:
            return await TgClient.bot.send_message(
                self.chat.id,
                text,
                disable_notification=True,
                reply_markup=buttons,
            )
        except Exception as e:
            LOGGER.error(f"Watch folder notification failed: {e}")
            return None

    async def reply(self, text=None, buttons=None, reply_markup=None, **_):
        return await self._send(text, reply_markup or buttons)

    async def reply_rich(self, rich_message=None, reply_markup=None, **_):
        text = getattr(rich_message, "text", None) or str(rich_message)
        return await self._send(text, reply_markup)


class WatchListener(Mirror):
    """Runs a dropped file/folder through the normal upload pipeline."""

    def __init__(self, held, name, chat_id):
        is_leech = bool(Config.WATCH_FOLDER_LEECH)
        super().__init__(
            client=None,
            message=WatchMessage(
                next(_MIDS), chat_id, "/leech" if is_leech else "/mirror"
            ),
            is_leech=is_leech,
        )
        # the original, parked in _processing until the upload is done
        self.held = held
        self.name = name
        self.is_super_chat = False
        self._finished = False
        # posted as the caption above the uploaded files
        self.message.text = f"📥 Watch folder: {self.name}"

    async def start(self):
        from ..core.telegram_manager import TgClient

        self.client = TgClient.bot
        await self.get_tag([])
        await self.before_start()
        if self.is_leech and not self.up_dest:
            self.up_dest = str(Config.LEECH_DUMP_CHAT or self.message.chat.id)

        target = ospath.join(self.dir, self.name)
        await to_thread(makedirs, self.dir, exist_ok=True)
        await to_thread(link_or_copy, self.held, target)
        self.size = await get_path_size(target)

        async with task_dict_lock:
            task_dict[self.mid] = QueueStatus(self, f"watch{self.mid}", "up")
        await self.on_download_complete()

    async def _finish(self, ok, reason=""):
        """Delete the original after a good upload, keep it in _failed
        otherwise. Runs once."""
        if self._finished:
            return
        self._finished = True
        _rename_attempts(ospath.basename(self.held), None)
        try:
            if ok:
                await to_thread(_delete, self.held)
            elif ospath.lexists(self.held):
                kept = await to_thread(move_unique, self.held, _sub_dir(FAILED_DIR))
                LOGGER.error(f"Watch folder kept {self.name} in {kept}: {reason}")
        except Exception as e:
            LOGGER.error(f"Watch folder cannot clean up {self.held}: {e}")

    async def on_upload_complete(
        self, link, files, folders, mime_type, *args, **kwargs
    ):
        # leech passes the number of files it could not upload as mime_type,
        # the host uploader sets failed_files; keep the original if any failed
        failed = getattr(self, "failed_files", 0)
        if self.is_leech and isinstance(mime_type, int):
            failed = failed or mime_type
        try:
            await super().on_upload_complete(
                link, files, folders, mime_type, *args, **kwargs
            )
        finally:
            # the upload is done even if the result message failed
            if failed:
                await self._finish(False, f"{failed} file(s) were not uploaded")
            else:
                await self._finish(True)

    async def on_upload_error(self, error):
        await self._finish(False, error)
        await super().on_upload_error(error)

    async def on_download_error(self, error, button=None):
        await self._finish(False, error)
        await super().on_download_error(error, button)


async def _process(path, chat_id):
    _RUNNING.add(path)
    name = ospath.basename(path.rstrip("/\\"))
    try:
        try:
            held = await to_thread(move_unique, path, _sub_dir(PROCESSING_DIR))
        except Exception as e:
            LOGGER.error(f"Watch folder cannot take {path}: {e}")
            return
        _rename_attempts(name, ospath.basename(held))
        listener = WatchListener(held, name, chat_id)
        try:
            await listener.start()
        except Exception as e:
            LOGGER.error(f"Watch folder failed for {name}: {e}")
            await listener._finish(False, str(e))
    finally:
        _RUNNING.discard(path)


async def scan_watch_folder():
    """Scan the watch folder once and submit every settled entry."""
    global _SEEN

    folder = Config.WATCH_FOLDER
    if not folder or not ospath.isdir(folder):
        return
    chat_id = Config.WATCH_FOLDER_CHAT_ID or Config.OWNER_ID
    try:
        chat_id = int(chat_id)
    except (TypeError, ValueError):
        pass
    now = time()
    settle = max(int(Config.WATCH_FOLDER_SETTLE), 0)
    try:
        entries = await to_thread(scan_folder, folder)
    except OSError as e:
        LOGGER.error(f"Watch folder cannot scan {folder}: {e}")
        return

    ready, _SEEN = scan_state(entries, _SEEN, settle, now)
    for path in ready:
        if path in _RUNNING:
            continue
        LOGGER.info(f"Watch folder picked up: {path}")
        task = create_task(_process(path, chat_id))
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)


def _recover_interrupted():
    """Entries left in _processing were cut off by a restart: put them back
    so they are uploaded again instead of being lost."""
    processing = _sub_dir(PROCESSING_DIR)
    if not ospath.isdir(processing):
        return
    attempts = _load_attempts()
    # counts of entries put back earlier and not picked up yet
    kept = {
        name: n
        for name, n in attempts.items()
        if ospath.lexists(ospath.join(Config.WATCH_FOLDER, name))
    }
    with scandir(processing) as it:
        entries = [e for e in it if not e.name.startswith(".")]
    for entry in entries:
        tries = attempts.get(entry.name, 0) + 1
        try:
            if tries >= MAX_INTERRUPTED:
                # probably the entry itself makes the bot crash
                failed = move_unique(entry.path, _sub_dir(FAILED_DIR))
                LOGGER.error(
                    f"Watch folder gave up on {entry.name} after {tries} "
                    f"restarts, kept in {failed}"
                )
                continue
            back = move_unique(entry.path, Config.WATCH_FOLDER)
            kept[ospath.basename(back)] = tries
            LOGGER.info(f"Watch folder will retry interrupted {back} [{tries}]")
        except Exception as e:
            LOGGER.error(f"Watch folder cannot recover {entry.path}: {e}")
    _save_attempts(kept)


def start_watch_folder():
    """Register the watcher on the bot scheduler (no-op when disabled)."""
    folder = Config.WATCH_FOLDER
    if not folder:
        return
    from apscheduler.triggers.interval import IntervalTrigger

    makedirs(folder, exist_ok=True)
    _recover_interrupted()
    interval = max(int(Config.WATCH_FOLDER_INTERVAL), 5)
    scheduler.add_job(
        scan_watch_folder,
        IntervalTrigger(seconds=interval),
        max_instances=1,
        coalesce=True,
    )
    if not scheduler.running:
        scheduler.start()
    LOGGER.info(f"Watch folder enabled: {folder} (scan every {interval}s)")
