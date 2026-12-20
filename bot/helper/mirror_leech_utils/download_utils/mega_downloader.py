from asyncio import (
    CancelledError,
    create_task,
    gather,
    sleep,
)
from os import path as ospath
from secrets import token_urlsafe
from time import time

import httpx
from aiofiles import open as aiopen
from aiofiles.os import makedirs, remove
from aiofiles.os import path as aiopath

from .... import LOGGER, task_dict, task_dict_lock
from ...ext_utils.task_manager import check_running_tasks, stop_duplicate_check
from ...mirror_leech_utils.status_utils.mega_status import MegaStatus
from ...mirror_leech_utils.status_utils.queue_status import QueueStatus
from ...telegram_helper.message_utils import send_message, send_status_message
from .mega_client import (
    MegaApiError,
    MegaQuotaError,
    counter_at,
    ctr_stream,
    file_cdn,
    key_from_node,
    list_folder,
    resolve_link,
)

CHUNK = 1024 * 1024

MIN_SPLIT = 8 * 1024 * 1024

BLOCK = 16

CONNECTIONS = 4

MAX_RESTARTS = 3

EXPIRED_STATUSES = (404, 410)

class _CdnExpired(Exception):
    pass

class _CdnForbidden(Exception):
    """Stops the whole task: retrying or moving on won't help."""

class MegaDownloader:
    def __init__(self, listener):
        self._listener = listener
        self._gid = token_urlsafe(10)
        self._processed = 0
        self._speed: float = 0
        self._last_time = 0.0
        self._last_bytes = 0

    @property
    def processed_bytes(self):
        return self._processed

    @property
    def speed(self):
        now = time()
        if (elapsed := now - self._last_time) > 0.5:
            self._speed = (self._processed - self._last_bytes) / elapsed
            self._last_time = now
            self._last_bytes = self._processed
        return int(self._speed)

    async def _segment(self, client, cdn_url, path, aes_key, nonce, start, end, done):
        at = start + done[0]
        if at > end:
            return

        aligned = (at // BLOCK) * BLOCK
        skip = at - aligned

        # Mega's CDN takes the byte range as a /start-end URL suffix
        async with client.stream("GET", f"{cdn_url}/{aligned}-{end}") as resp:
            if resp.status_code in EXPIRED_STATUSES:
                raise _CdnExpired(f"CDN answered HTTP {resp.status_code}")
            if resp.status_code == 509:
                raise _CdnForbidden(
                    "Mega transfer quota exceeded, try again later"
                )
            if resp.status_code == 403:
                raise _CdnForbidden("CDN answered HTTP 403")
            if resp.status_code not in (200, 206):
                raise ConnectionError(f"CDN answered HTTP {resp.status_code}")

            async with aiopen(path, "r+b") as f:
                await f.seek(at)
                cipher = ctr_stream(aes_key, counter_at(nonce, aligned))

                async for chunk in resp.aiter_bytes(CHUNK):
                    if self._listener.is_cancelled:
                        return

                    plain = cipher.update(chunk)
                    if skip:
                        if len(plain) <= skip:
                            skip -= len(plain)
                            continue
                        plain, skip = plain[skip:], 0

                    await f.write(plain)
                    done[0] += len(plain)
                    self._processed += len(plain)

        if not self._listener.is_cancelled and done[0] < end - start + 1:
            raise ConnectionError(
                f"CDN closed after {done[0]} of {end - start + 1} bytes"
            )

    @staticmethod
    def _dest(base, *parts):
        clean = [
            piece
            for part in parts
            for piece in str(part).replace("\\", "/").split("/")
            if piece and piece not in (".", "..")
        ]
        return ospath.join(base, *clean) if clean else base

    def _spans(self, size):
        if size <= 0:
            return [(0, 0)]
        want = max(1, CONNECTIONS)
        if size < MIN_SPLIT or want == 1:
            return [(0, size - 1)]

        count = min(want, max(1, size // MIN_SPLIT))
        step = ((size // count) // BLOCK) * BLOCK or BLOCK

        spans = []
        for index in range(count):
            start = index * step
            end = size - 1 if index == count - 1 else start + step - 1
            if start <= end:
                spans.append((start, end))
        return spans

    async def _remint(self, client, item, folder_handle):
        if folder_handle is None:
            link = self._listener.link["mega"]
            resolved = await resolve_link(
                client, link["kind"], link["handle"], link["key"]
            )
            fresh = (resolved.get("files") or [None])[0]
            if not fresh or not fresh.get("cdn_url"):
                raise MegaApiError("gateway returned no CDN URL")
            item.update(fresh)
            return fresh["cdn_url"]

        cdn_url, size = await file_cdn(client, folder_handle, item["handle"])
        item["size"] = size or item.get("size", 0)
        return cdn_url

    async def _download_file(self, client, item, folder_handle, dest):
        await makedirs(ospath.dirname(dest), exist_ok=True)

        cdn_url = item.get("cdn_url") or ""
        progress = None
        sized_for = None
        restarts = 0
        max_restarts = max(1, MAX_RESTARTS)

        while True:
            if self._listener.is_cancelled:
                return False
            try:
                aes_key, nonce = (
                    (item["aes_key"], item["nonce"])
                    if "aes_key" in item
                    else key_from_node(item)
                )

                if not cdn_url:
                    cdn_url, size = await file_cdn(
                        client, folder_handle, item["handle"]
                    )
                    size = size or item.get("size", 0)
                else:
                    size = item.get("size", 0)

                if size == 0:
                    async with aiopen(dest, "wb"):
                        pass
                    return True
                if progress is None or size != sized_for:
                    if progress:
                        # starting over: forget what this file had counted
                        self._processed -= sum(d[0] for d in progress)
                    async with aiopen(dest, "wb") as f:
                        await f.truncate(size)
                    progress = [[0] for _ in self._spans(size)]
                    sized_for = size

                tasks = [
                    create_task(
                        self._segment(
                            client,
                            cdn_url,
                            dest,
                            aes_key,
                            nonce,
                            start,
                            end,
                            done,
                        )
                    )
                    for (start, end), done in zip(self._spans(size), progress)
                ]
                try:
                    await gather(*tasks)
                except BaseException:
                    for task in tasks:
                        task.cancel()
                    await gather(*tasks, return_exceptions=True)
                    raise
                return not self._listener.is_cancelled

            except _CdnExpired as e:
                if self._listener.is_cancelled:
                    return False
                if restarts >= max_restarts:
                    raise
                restarts += 1
                cdn_url = await self._remint(client, item, folder_handle)
                LOGGER.info(
                    f"Mega: {type(e).__name__}: {e} on {item['name']}, re-minted the sealed URL "
                    f"[{restarts}/{max_restarts}]"
                )
                await sleep(3)

            except (_CdnForbidden, MegaQuotaError):
                raise

            except (
                MegaApiError,
                ConnectionError,
                TimeoutError,
                httpx.HTTPError,
            ) as e:
                if self._listener.is_cancelled:
                    return False
                if restarts >= max_restarts:
                    raise
                restarts += 1
                LOGGER.info(
                    f"Mega: {type(e).__name__}: {e} on {item['name']}, retrying the same URL "
                    f"[{restarts}/{max_restarts}]"
                )
                await sleep(3)

    async def _register(self):
        async with task_dict_lock:
            task_dict[self._listener.mid] = MegaStatus(
                self._listener, self, self._gid
            )

    async def add_download(self, path):
        link = self._listener.link["mega"]
        kind = link["kind"]
        handle = link["handle"]
        key = link["key"]

        connections = max(1, CONNECTIONS)
        limits = httpx.Limits(max_connections=max(4, connections + 2))
        timeout = httpx.Timeout(None, connect=60, read=120)

        async with httpx.AsyncClient(limits=limits, timeout=timeout) as client:
            try:
                if kind == "file":
                    resolved = await resolve_link(client, kind, handle, key)
                    files = resolved["files"]
                    title = resolved["name"]
                    folder_handle = None
                else:
                    listing = await list_folder(
                        client,
                        handle,
                        key,
                        link.get("target", ""),
                        link.get("target_kind", ""),
                    )
                    files = listing["files"]
                    title = listing["name"]
                    folder_handle = handle
            except (MegaApiError, ValueError, ConnectionError, httpx.HTTPError) as e:
                await self._listener.on_download_error(f"Mega: {e}")
                return

            if not files:
                await self._listener.on_download_error(
                    "Mega: no downloadable files found"
                )
                return

            self._listener.size = sum(item.get("size", 0) for item in files)
            if not self._listener.name:
                self._listener.name = title
            # only a file link (or a /file/X link inside a folder) is saved
            # as a bare file; a folder keeps its folder even with one file
            single = len(files) == 1 and (
                kind == "file" or link.get("target_kind") == "file"
            )
            msg, button = await stop_duplicate_check(self._listener)
            if msg:
                await self._listener.on_download_error(msg, button)
                return

            add_to_queue, event = await check_running_tasks(self._listener, "dl")
            if add_to_queue:
                LOGGER.info(f"Added to Queue/Download: {self._listener.name}")
                async with task_dict_lock:
                    task_dict[self._listener.mid] = QueueStatus(
                        self._listener, self._gid, "dl"
                    )
                await self._listener.on_download_start()
                if self._listener.multi <= 1 and not self._listener.is_rss:
                    await send_status_message(self._listener.message)
                await event.wait()
                if self._listener.is_cancelled:
                    return

            await self._register()

            if add_to_queue:
                LOGGER.info(
                    f"Start Queued Download from Mega: {self._listener.name}"
                )
            else:
                LOGGER.info(
                    f"Download from Mega: {self._listener.name} "
                    f"({len(files)} file{'s' if len(files) != 1 else ''})"
                )
                await self._listener.on_download_start()
                if self._listener.multi <= 1 and not self._listener.is_rss:
                    await send_status_message(self._listener.message)

            await self._run(client, path, folder_handle, files, single)

    async def _run(self, client, path, folder_handle, files, single):
        base = path if single else self._dest(path, self._listener.name)
        failed = []

        for item in files:
            if self._listener.is_cancelled:
                return
            if single:
                name = self._listener.name
            else:
                name = item["name"]
            dest = self._dest(base, item.get("path", ""), name)

            try:
                await self._download_file(client, item, folder_handle, dest)
            except CancelledError:
                raise
            except (_CdnForbidden, MegaQuotaError) as e:
                LOGGER.error(f"Mega: {item['name']} failed: {e}; aborting the task")
                if await aiopath.exists(dest):
                    await remove(dest)
                await self._listener.on_download_error(f"Mega: {e}")
                return
            except Exception as e:
                if self._listener.is_cancelled:
                    return
                LOGGER.error(f"Mega: {item['name']} failed: {e}")
                failed.append(f"{item['name']} ({e})")
                if await aiopath.exists(dest):
                    await remove(dest)
                continue

        if self._listener.is_cancelled:
            return

        if len(failed) == len(files):
            await self._listener.on_download_error(
                f"Mega: every file failed ({'; '.join(failed[:3])})"
            )
            return

        if failed:
            LOGGER.info(f"Mega: {len(failed)} of {len(files)} file(s) failed")
            self._listener.size = self._processed
            shown = "\n".join(f"• {f}" for f in failed[:20])
            more = f"\n...and {len(failed) - 20} more" if len(failed) > 20 else ""
            await send_message(
                self._listener.message,
                f"Mega: {len(failed)} of {len(files)} file(s) failed and will be "
                f"missing from the upload:\n{shown}{more}",
            )

        await self._listener.on_download_complete()

    async def cancel_task(self):
        if self._listener.is_cancelled:
            return
        self._listener.is_cancelled = True
        LOGGER.info(f"Cancelling Download: {self._listener.name}")
        await self._listener.on_download_error("Stopped by User!")

async def add_mega_download(listener, path):
    await MegaDownloader(listener).add_download(path)
