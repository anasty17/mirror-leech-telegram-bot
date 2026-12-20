"""Shared wait loop for debrid services (TorBox, AllDebrid).

They all work the same way: hand the link/torrent over, ask "is it ready?"
every few seconds, give up on errors, dead torrents or a time limit.
"""

from asyncio import get_running_loop, sleep
from typing import Any, Awaitable, Callable

from .... import LOGGER
from ...ext_utils.exceptions import DirectDownloadLinkException


class DebridRetryableError(DirectDownloadLinkException):
    """A temporary failure (network, 5xx, 429): worth asking again."""


async def poll_until_ready(
    fetch: Callable[[], Awaitable[dict[str, Any]]],
    *,
    service: str,
    is_ready: Callable[[dict[str, Any]], bool],
    error_of: Callable[[dict[str, Any]], str],
    is_stalled: Callable[[dict[str, Any]], bool] = lambda item: False,
    is_cancelled: Callable[[], bool] | None = None,
    progress_callback: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    poll_interval: float = 5.0,
    stall_wait: float = 180.0,
    max_wait: float = 7200.0,
    max_poll_errors: int = 5,
) -> dict[str, Any]:
    """Call `fetch()` until `is_ready(item)`.

    Fails when `error_of(item)` returns a message, when `is_stalled(item)`
    stays true for `stall_wait` seconds, after `max_wait` seconds, or after
    `max_poll_errors` temporary failures in a row.
    """
    loop = get_running_loop()
    started = loop.time()
    stall_started = 0.0
    poll_errors = 0

    while True:
        if is_cancelled and is_cancelled():
            raise DirectDownloadLinkException(f"ERROR: {service} task cancelled")

        try:
            item = await fetch()
            poll_errors = 0
        except DebridRetryableError as exc:
            poll_errors += 1
            if poll_errors >= max_poll_errors:
                raise
            LOGGER.warning(f"{service}: status check failed ({poll_errors}): {exc}")
            await sleep(poll_interval)
            continue

        if progress_callback:
            await progress_callback(item)

        if is_ready(item):
            return item

        if err := error_of(item):
            raise DirectDownloadLinkException(f"ERROR: {service} failed: {err}")

        now = loop.time()
        if is_stalled(item):
            if not stall_started:
                stall_started = now
            elif now - stall_started >= stall_wait:
                raise DirectDownloadLinkException(
                    f"ERROR: {service} torrent stalled: no seeds / peers "
                    f"for {int(stall_wait)}s"
                )
        else:
            stall_started = 0.0

        if now - started >= max_wait:
            raise DirectDownloadLinkException(
                f"ERROR: {service} gave up after {int(max_wait)}s"
            )

        await sleep(poll_interval)
