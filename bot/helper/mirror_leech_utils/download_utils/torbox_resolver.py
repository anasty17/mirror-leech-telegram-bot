from asyncio import Semaphore, gather, sleep
from typing import Any, Awaitable, Callable

from httpx import AsyncClient, HTTPError

from .... import LOGGER
from ....core.config_manager import Config
from ...ext_utils.exceptions import DirectDownloadLinkException
from .debrid_utils import DebridRetryableError, poll_until_ready

_API_BASE = "https://api.torbox.app/v1/api"
_TIMEOUT = 45.0
_POLL_INTERVAL = 5.0
_MAX_WAIT = 7200.0
_STALL_WAIT = 180.0
_MAX_POLL_ERRORS = 5
_UNLOCK_CONCURRENCY = 3
_UNLOCK_ATTEMPTS = 3

_READY_STATES = {"cached", "completed", "uploading"}
_ERROR_STATES = {"error", "failed", "missingfiles", "dead", "unknown"}

IsCancelled = Callable[[], bool] | None
ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]] | None


_RetryableError = DebridRetryableError


def get_torbox_token(listener=None) -> str:
    user_dict = getattr(listener, "user_dict", None) or {}
    token = (user_dict.get("TORBOX_API_KEY") or Config.TORBOX_API_KEY or "").strip()
    if not token:
        raise DirectDownloadLinkException(
            "ERROR: TORBOX_API_KEY is not set in user settings or config"
        )
    return token


def _client(token: str) -> AsyncClient:
    return AsyncClient(
        timeout=_TIMEOUT,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "mltb-torbox/1.0",
        },
    )


def _err(payload: Any) -> str:
    if isinstance(payload, dict):
        return str(
            payload.get("detail")
            or payload.get("message")
            or payload.get("error")
            or payload
        )
    return str(payload)


async def _api(
    client: AsyncClient,
    method: str,
    endpoint: str,
    *,
    params: dict[str, Any] | None = None,
    files: Any = None,
    json: Any = None,
) -> Any:
    try:
        res = await client.request(
            method,
            f"{_API_BASE}{endpoint}",
            params=params,
            files=files,
            json=json,
        )
    except HTTPError as exc:
        raise _RetryableError(f"ERROR: TorBox network error: {exc}") from exc

    try:
        payload = res.json()
    except ValueError:
        payload = None

    if res.status_code >= 400:
        detail = _err(payload) if payload is not None else res.reason_phrase
        msg = f"ERROR: TorBox HTTP {res.status_code}: {detail}"
        if res.status_code >= 500 or res.status_code == 429:
            raise _RetryableError(msg)
        raise DirectDownloadLinkException(msg)

    if not isinstance(payload, dict):
        raise _RetryableError("ERROR: TorBox returned malformed response")

    if payload.get("success") is not True:
        raise DirectDownloadLinkException(f"ERROR: TorBox: {_err(payload)}")

    return payload.get("data")


def _first_item(data: Any) -> dict[str, Any]:
    if isinstance(data, list):
        return data[0] if data else {}
    if isinstance(data, dict):
        return next(
            (
                data[key]
                for key in ("torrent", "webdl", "download", "item")
                if isinstance(data.get(key), dict)
            ),
            data,
        )
    return {}


def _is_ready(item: dict[str, Any]) -> bool:
    if item.get("download_finished") is True or item.get("download_present") is True:
        return True
    state = str(item.get("download_state") or "").lower()
    return state in _READY_STATES and bool(item.get("files"))


def _has_error(item: dict[str, Any]) -> str:
    if item.get("error"):
        return str(item["error"])
    state = str(item.get("download_state") or "").lower()
    return state if state in _ERROR_STATES else ""


def _is_stalled(item: dict[str, Any]) -> bool:
    state = str(item.get("download_state") or "").lower()
    if "stalled" in state:
        return True
    return not int(item.get("seeds") or 0) and not int(item.get("peers") or 0)


async def delete_torrent(token: str, torrent_id: int | str) -> bool:
    try:
        async with _client(token) as client:
            await _api(
                client,
                "POST",
                "/torrents/controltorrent",
                json={"torrent_id": int(torrent_id), "operation": "delete"},
            )
        return True
    except Exception as exc:
        LOGGER.warning(f"TorBox: failed to delete torrent {torrent_id}: {exc}")
        return False


async def delete_web_download(token: str, web_id: int | str) -> bool:
    try:
        async with _client(token) as client:
            # both id names are sent: webdl endpoints are not consistent about it
            await _api(
                client,
                "POST",
                "/webdl/controlwebdownload",
                json={
                    "webdl_id": int(web_id),
                    "web_id": int(web_id),
                    "operation": "delete",
                },
            )
        return True
    except Exception as exc:
        LOGGER.warning(f"TorBox: failed to delete webdl {web_id}: {exc}")
        return False


async def _wait_ready(
    client: AsyncClient,
    item_id: int | str,
    kind: str,
    is_cancelled: IsCancelled,
    progress_callback: ProgressCallback,
) -> dict[str, Any]:
    endpoint = "/torrents/mylist" if kind == "torrent" else "/webdl/mylist"
    params = {"id": str(item_id), "bypass_cache": "true"}

    async def fetch():
        item = _first_item(await _api(client, "GET", endpoint, params=params))
        if not item:
            raise DirectDownloadLinkException(
                f"ERROR: TorBox returned no {kind} status for {item_id}"
            )
        return item

    return await poll_until_ready(
        fetch,
        service="TorBox",
        is_ready=_is_ready,
        error_of=_has_error,
        is_stalled=_is_stalled if kind == "torrent" else (lambda item: False),
        is_cancelled=is_cancelled,
        progress_callback=progress_callback,
        poll_interval=_POLL_INTERVAL,
        stall_wait=_STALL_WAIT,
        max_wait=_MAX_WAIT,
        max_poll_errors=_MAX_POLL_ERRORS,
    )


async def _request_file_link(
    client: AsyncClient, token: str, kind: str, item_id: int | str, file_id: int | str
) -> str:
    endpoint = "/torrents/requestdl" if kind == "torrent" else "/webdl/requestdl"
    id_key = "torrent_id" if kind == "torrent" else "web_id"
    params = {"token": token, id_key: str(item_id), "file_id": str(file_id)}

    for attempt in range(1, _UNLOCK_ATTEMPTS + 1):
        try:
            data = await _api(client, "GET", endpoint, params=params)
            if isinstance(data, str) and data:
                return data
            raise _RetryableError("ERROR: TorBox did not return a direct URL")
        except _RetryableError:
            if attempt == _UNLOCK_ATTEMPTS:
                raise
            await sleep(attempt * 2)


def _file_dir(full_name: str, title: str) -> str:
    parts = [p for p in full_name.strip("/").split("/") if p]
    folders = parts[:-1]
    # the task folder is already named after the title
    if folders and folders[0] == title:
        folders = folders[1:]
    return "/".join(folders)


async def _payload(
    client: AsyncClient, token: str, item: dict[str, Any], kind: str, item_id
) -> dict[str, Any]:
    files = [f for f in item.get("files") or [] if isinstance(f, dict)]
    files = [f for f in files if f.get("id") is not None]
    if not files:
        raise DirectDownloadLinkException("ERROR: TorBox returned no files")

    title = item.get("name") or "TorBox"
    semaphore = Semaphore(_UNLOCK_CONCURRENCY)

    async def one(file_item: dict[str, Any]) -> dict[str, Any]:
        async with semaphore:
            direct = await _request_file_link(
                client, token, kind, item_id, file_item["id"]
            )
        full_name = file_item.get("name") or file_item.get("short_name") or "file"
        filename = file_item.get("short_name") or full_name.rstrip("/").split("/")[-1]
        return {
            "filename": filename or "file",
            "path": _file_dir(full_name, title),
            "url": direct,
            "size": int(file_item.get("size") or 0),
        }

    # results keep the torrent's file order; on failure stop the rest
    tasks = [one(f) for f in files]
    results = await gather(*tasks, return_exceptions=True)
    if errors := [r for r in results if isinstance(r, BaseException)]:
        raise errors[0]

    return {
        "title": title,
        "total_size": sum(x["size"] for x in results),
        "contents": results,
    }


async def _resolve(
    token: str,
    kind: str,
    create: Callable[[AsyncClient], Awaitable[Any]],
    is_cancelled: IsCancelled,
    progress_callback: ProgressCallback,
) -> dict[str, Any]:
    async with _client(token) as client:
        entry = _first_item(await create(client))
        if kind == "torrent":
            item_id = entry.get("torrent_id") or entry.get("id")
        else:
            item_id = (
                entry.get("webdownload_id") or entry.get("web_id") or entry.get("id")
            )
        if not item_id:
            raise DirectDownloadLinkException(f"ERROR: TorBox did not return {kind} id")

        try:
            item = await _wait_ready(
                client, item_id, kind, is_cancelled, progress_callback
            )
            if is_cancelled and is_cancelled():
                raise DirectDownloadLinkException("ERROR: TorBox task cancelled")
            result = await _payload(client, token, item, kind, item_id)
        except BaseException:
            if kind == "torrent":
                await delete_torrent(token, item_id)
            else:
                await delete_web_download(token, item_id)
            raise

    result[f"torbox_{'torrent' if kind == 'torrent' else 'web'}_id"] = item_id
    return result


async def torbox_resolve_magnet(
    token: str,
    magnet: str,
    *,
    is_cancelled: IsCancelled = None,
    progress_callback: ProgressCallback = None,
) -> dict[str, Any]:
    LOGGER.info("TorBox: creating torrent from magnet")
    files = {
        "magnet": (None, magnet),
        "seed": (None, "3"),  # 3 = don't seed
        "allow_zip": (None, "true"),
    }
    return await _resolve(
        token,
        "torrent",
        lambda c: _api(c, "POST", "/torrents/createtorrent", files=files),
        is_cancelled,
        progress_callback,
    )


async def torbox_resolve_torrent(
    token: str,
    torrent_bytes: bytes,
    filename: str,
    *,
    is_cancelled: IsCancelled = None,
    progress_callback: ProgressCallback = None,
) -> dict[str, Any]:
    LOGGER.info(f"TorBox: creating torrent from file: {filename}")
    files = {
        "file": (filename, torrent_bytes, "application/x-bittorrent"),
        "seed": (None, "3"),
        "allow_zip": (None, "true"),
    }
    return await _resolve(
        token,
        "torrent",
        lambda c: _api(c, "POST", "/torrents/createtorrent", files=files),
        is_cancelled,
        progress_callback,
    )


async def torbox_resolve(
    token: str,
    link: str,
    *,
    is_cancelled: IsCancelled = None,
    progress_callback: ProgressCallback = None,
) -> dict[str, Any]:
    LOGGER.info("TorBox: creating web download")
    files = {"link": (None, link)}
    return await _resolve(
        token,
        "webdl",
        lambda c: _api(c, "POST", "/webdl/createwebdownload", files=files),
        is_cancelled,
        progress_callback,
    )


async def fetch_torrent_file(url: str) -> bytes:
    try:
        async with AsyncClient(timeout=_TIMEOUT, follow_redirects=True) as client:
            res = await client.get(url)
            res.raise_for_status()
            return res.content
    except HTTPError as exc:
        raise DirectDownloadLinkException(
            f"ERROR: Could not fetch torrent file: {exc}"
        ) from exc
