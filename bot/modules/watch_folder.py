"""Watch folder service: mirror/leech files dropped into a local folder."""

from asyncio import create_task
from itertools import count
from os import makedirs, path as ospath, rename, scandir
from shutil import move
from time import time
from types import SimpleNamespace

from .. import LOGGER, scheduler, task_dict, task_dict_lock
from ..core.config_manager import Config
from ..helper.ext_utils.files_utils import get_path_size
from ..helper.ext_utils.watch_folder import scan_state
from ..helper.mirror_leech_utils.status_utils.queue_status import QueueStatus
from .mirror_leech import Mirror

_MIDS = count(9_000_000_000)
_SEEN = {}
_RUNNING = set()


def _failed_dir():
    return ospath.join(Config.WATCH_FOLDER, "_failed")


def _quarantine(source, reason):
    if not ospath.exists(source):
        return
    try:
        failed = _failed_dir()
        makedirs(failed, exist_ok=True)
        move(source, ospath.join(failed, ospath.basename(source)))
        LOGGER.error(f"Watch folder moved {source} to {failed}: {reason}")
    except Exception as e:
        LOGGER.error(f"Watch folder cannot quarantine {source}: {e}")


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

    def __init__(self, source, chat_id):
        is_leech = bool(Config.WATCH_FOLDER_LEECH)
        super().__init__(
            client=None,
            message=WatchMessage(
                next(_MIDS), chat_id, "/leech" if is_leech else "/mirror"
            ),
            is_leech=is_leech,
        )
        self.source = source
        self.name = ospath.basename(source.rstrip("/\\"))
        self.is_super_chat = False
        # posted as the caption above the uploaded files
        self.message.text = f"📥 Watch folder: {self.name}"

    async def start(self):
        from ..core.telegram_manager import TgClient

        self.client = TgClient.bot
        await self.get_tag([])
        await self.before_start()
        if self.is_leech and not self.up_dest:
            self.up_dest = str(Config.LEECH_DUMP_CHAT or self.message.chat.id)

        makedirs(self.dir, exist_ok=True)
        target = ospath.join(self.dir, self.name)
        try:
            rename(self.source, target)
        except OSError:
            move(self.source, target)
        self.size = await get_path_size(target)

        async with task_dict_lock:
            task_dict[self.mid] = QueueStatus(self, f"watch{self.mid}", "up")
        await self.on_download_complete()

    async def _salvage(self):
        try:
            source = ospath.join(self.dir, self.name)
            if ospath.exists(source):
                failed = _failed_dir()
                makedirs(failed, exist_ok=True)
                move(source, ospath.join(failed, self.name))
        except Exception as e:
            LOGGER.error(f"Watch folder cannot keep {self.name}: {e}")

    async def on_upload_error(self, error):
        await self._salvage()
        await super().on_upload_error(error)

    async def on_download_error(self, error, button=None):
        await self._salvage()
        await super().on_download_error(error, button)


async def _process(path, chat_id):
    _RUNNING.add(path)
    listener = None
    try:
        listener = WatchListener(path, chat_id)
        await listener.start()
    except Exception as e:
        LOGGER.error(f"Watch folder failed for {path}: {e}")
        if listener:
            await listener._salvage()
        _quarantine(path, str(e))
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
    reserved = {"_failed", "_processing"}

    entries = []
    try:
        with scandir(folder) as it:
            for entry in it:
                if entry.is_dir() and entry.name in reserved:
                    continue
                try:
                    stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                entries.append((entry.path, stat.st_size, stat.st_mtime))
    except OSError as e:
        LOGGER.error(f"Watch folder cannot scan {folder}: {e}")
        return

    ready, _SEEN = scan_state(entries, _SEEN, settle, now)
    for path in ready:
        if path in _RUNNING:
            continue
        LOGGER.info(f"Watch folder picked up: {path}")
        create_task(_process(path, chat_id))


def start_watch_folder():
    """Register the watcher on the bot scheduler (no-op when disabled)."""
    folder = Config.WATCH_FOLDER
    if not folder:
        return
    from apscheduler.triggers.interval import IntervalTrigger

    makedirs(folder, exist_ok=True)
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
