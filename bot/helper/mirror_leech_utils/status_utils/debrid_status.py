from .... import LOGGER
from ...ext_utils.status_utils import (
    MirrorStatus,
    get_readable_file_size,
    get_readable_time,
)


def _num(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _torbox(item):
    return {
        "name": item.get("name"),
        "state": item.get("download_state"),
        "progress": _num(item.get("progress")),
        "size": _num(item.get("size")),
        "speed": _num(item.get("download_speed")),
        "eta": _num(item.get("eta")),
        "seeds": _num(item.get("seeds")),
        "peers": _num(item.get("peers")),
    }


def _alldebrid(item):
    if item.get("phase") == "unlock":
        return {"state": "unlocking links", "progress": 1.0}
    size = _num(item.get("size"))
    done = _num(item.get("downloaded"))
    speed = _num(item.get("downloadSpeed"))
    return {
        "name": item.get("filename"),
        "state": item.get("status"),
        "progress": done / size if size else 0.0,
        "size": size,
        "speed": speed,
        "eta": (size - done) / speed if speed and size > done else 0,
        "seeds": _num(item.get("seeders")),
        "peers": 0,
    }


_MAPPERS = {"TorBox": _torbox, "AllDebrid": _alldebrid}


class DebridStatus:
    """Shown while a debrid service (TorBox, AllDebrid) downloads the item
    on its side, before the bot downloads it from there."""

    def __init__(self, listener, gid, service):
        self.listener = listener
        self._gid = gid
        self._service = service
        self._map = _MAPPERS[service]
        self._info = {}
        self.tool = service.lower()

    async def update(self, item):
        self._info = {**self._info, **self._map(item)}

    def _get(self, key):
        return self._info.get(key) or 0

    def gid(self):
        return self._gid

    def name(self):
        name = self.listener.name or self._info.get("name") or self._service
        state = self._info.get("state") or "starting"
        return f"{name} [{self._service}: {state}]"

    def status(self):
        return MirrorStatus.STATUS_DOWNLOAD

    def _progress(self):
        return min(max(self._get("progress"), 0), 1)

    def size(self):
        return get_readable_file_size(self._get("size"))

    def processed_bytes(self):
        return get_readable_file_size(self._get("size") * self._progress())

    def progress(self):
        return f"{round(self._progress() * 100, 2)}%"

    def speed(self):
        return f"{get_readable_file_size(self._get('speed'))}/s"

    def eta(self):
        eta = self._get("eta")
        return get_readable_time(int(eta)) if eta > 0 else "-"

    def seeders_num(self):
        return int(self._get("seeds"))

    def leechers_num(self):
        return int(self._get("peers"))

    def task(self):
        return self

    async def cancel_task(self):
        self.listener.is_cancelled = True
        LOGGER.info(f"Cancelling {self._service}: {self.name()}")
        await self.listener.on_download_error("Download Cancelled by User!")
