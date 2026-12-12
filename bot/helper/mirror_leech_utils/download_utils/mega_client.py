from asyncio import sleep
from base64 import b64decode, b64encode
from random import uniform
from urllib.parse import quote, unquote, urlencode, urlparse

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .... import LOGGER
from ...ext_utils.exceptions import DirectDownloadLinkException

BLOCK = 16

_API_ATTEMPTS = 4

_MAX_RETRY_DELAY = 30

GATEWAY_BASE = "https://api.piyann.my.id"

_RETRY_STATUSES = (408, 425, 429, 500, 502, 503, 504)

_RATE_LIMIT_HINTS = ("rate limit", "rate-limit", "too many request", "slow down")

class MegaApiError(Exception):
    def __init__(self, message, context=""):
        self.message = message
        super().__init__(f"{message} ({context})" if context else message)

def b64url_decode(value):
    value = (value or "").replace("-", "+").replace("_", "/")
    return b64decode(value + "=" * (-len(value) % 4))

def b64url_encode(raw):
    return b64encode(raw).decode().replace("+", "-").replace("/", "_").rstrip("=")

def _aes_ctr(key, counter):
    return Cipher(algorithms.AES(key), modes.CTR(counter)).decryptor()

def ctr_stream(key, counter):
    return _aes_ctr(key, counter)

def counter_at(nonce, offset):
    return bytes(nonce[:8]) + (offset // BLOCK).to_bytes(8, "big")

def key_from_node(node):
    raw = b64url_decode(node["key_b64"])
    if len(raw) < 32:
        raise ValueError(f"node key too short: {len(raw)} bytes")
    aes_key = bytes(a ^ b for a, b in zip(raw[:16], raw[16:32]))
    return aes_key, raw[16:24]

_MEGA_DOMAINS = ("mega.nz", "mega.co.nz", "mega.io")

def is_mega_link(url):
    domain = (urlparse(url).hostname or "").lower()
    return any(domain == x or domain.endswith(f".{x}") for x in _MEGA_DOMAINS)

def parse_mega_link(url):
    parsed = urlparse(url)
    fragment = unquote(parsed.fragment or "").strip()
    segments = [s for s in (parsed.path or "").split("/") if s]

    if not fragment and "%23" in url:
        parsed = urlparse(url.replace("%23", "#", 1))
        fragment = unquote(parsed.fragment or "").strip()
        segments = [s for s in (parsed.path or "").split("/") if s]

    kind = handle = key = ""
    target = target_kind = ""

    if segments and segments[0] in ("folder", "file"):
        kind = segments[0]
        handle = segments[1] if len(segments) > 1 else ""
        key, *tail = fragment.split("/")
        for i in range(0, len(tail) - 1, 2):
            if tail[i] in ("folder", "file") and tail[i + 1]:
                target_kind, target = tail[i], tail[i + 1]
    elif fragment.startswith("F!"):
        bits = fragment[2:].split("!")
        kind, handle = "folder", bits[0] if bits else ""
        key = bits[1] if len(bits) > 1 else ""
    elif fragment.startswith("!"):
        bits = fragment[1:].split("!")
        kind, handle = "file", bits[0] if bits else ""
        key = bits[1] if len(bits) > 1 else ""

    if not kind or not handle or not key:
        raise DirectDownloadLinkException(f"ERROR: Unrecognised Mega link: {url}")

    parsed_link = {"kind": kind, "handle": handle, "key": key}
    if target and kind == "folder":
        parsed_link["target"] = target
        parsed_link["target_kind"] = target_kind
    return parsed_link

def _safe_name(name, fallback):
    cleaned = (name or "").replace("/", "_").replace("\\", "_").strip().strip(".")
    return cleaned or fallback

def _safe_relpath(path):
    parts = [_safe_name(part, "") for part in (path or "").replace("\\", "/").split("/")]
    return "/".join(part for part in parts if part)

def _path_within(folders, parent, target):
    segments = []
    node = parent
    for _ in range(len(folders) + 1):
        if node == target:
            return "/".join(reversed(segments))
        folder = folders.get(node)
        if not folder:
            return None
        segments.append(_safe_name(folder.get("name"), node))
        node = folder.get("parent") or ""
    return None

def _gateway_base():
    return GATEWAY_BASE.rstrip("/")

def _retry_after(resp):
    headers = getattr(resp, "headers", None)
    return headers.get("Retry-After") if headers else None

def _retry_delay(attempt, retry_after=None):
    if retry_after:
        try:
            return min(float(retry_after), _MAX_RETRY_DELAY) + uniform(0, 1.5)
        except (TypeError, ValueError):
            pass
    return min(2**attempt, _MAX_RETRY_DELAY) + uniform(0, 1.5)

def _is_rate_limited(reason):
    text = str(reason).lower()
    return any(hint in text for hint in _RATE_LIMIT_HINTS)

async def _gateway_attempt(client, req_url, context, attempt):
    try:
        resp = await client.get(req_url)
        if resp.status_code in _RETRY_STATUSES:
            reason = (
                "gateway rate limited"
                if resp.status_code == 429
                else f"gateway returned HTTP {resp.status_code}"
            )
            return None, reason, _retry_delay(attempt, _retry_after(resp))
        if resp.status_code != 200:
            raise MegaApiError(f"gateway returned HTTP {resp.status_code}", context)
        body = resp.json()
    except MegaApiError:
        raise
    except Exception as e:
        reason = f"gateway unreachable ({e.__class__.__name__}: {e})"
        return None, reason, _retry_delay(attempt)

    if body.get("success"):
        return body, None, None

    reason = body.get("error") or "unknown gateway error"
    if not _is_rate_limited(reason):
        raise MegaApiError(reason, context)
    return None, reason, _retry_delay(attempt)

async def _gateway_get(client, path, params, context):
    query = urlencode(params or {}, safe="%")
    req_url = f"{_gateway_base()}/api/public/mega{path}"
    if query:
        req_url = f"{req_url}?{query}"
    reason = "unknown gateway error"

    for attempt in range(1, _API_ATTEMPTS + 1):
        body, reason, delay = await _gateway_attempt(client, req_url, context, attempt)
        if body is not None:
            return body
        if attempt == _API_ATTEMPTS:
            break
        wait = delay or 0
        LOGGER.info(
            f"Mega gateway: {reason} while {context}, retrying in "
            f"{wait:.1f}s [{attempt}/{_API_ATTEMPTS}]"
        )
        await sleep(wait)

    raise MegaApiError(f"{reason} after {_API_ATTEMPTS} attempts", context)

def _reconstruct_url(kind, handle, key):
    return f"https://mega.nz/{kind}/{handle}%23{quote(key, safe='')}"

def _normalise_file(f):
    key_b64 = f.get("key_b64") or ""
    if "aes_key" in f:
        aes_key = b64url_decode(f["aes_key"])
        nonce = b64url_decode(f["nonce"])
    elif key_b64:
        raw = b64url_decode(key_b64)
        if len(raw) < 32:
            raise ValueError(f"node key too short: {len(raw)} bytes")
        aes_key = bytes(a ^ b for a, b in zip(raw[:16], raw[16:32]))
        nonce = raw[16:24]
    else:
        aes_key = b""
        nonce = b""

    return {
        "handle": f["handle"],
        "name": _safe_name(f.get("name"), f["handle"]),
        "path": _safe_relpath(f.get("path")),
        "size": int(f.get("size") or 0),
        "aes_key": aes_key,
        "nonce": nonce,
        "cdn_url": f.get("cdn_url") or f.get("url") or "",
        "key_b64": key_b64,
    }

async def resolve_link(client, kind, handle, key):
    url = _reconstruct_url(kind, handle, key)
    body = await _gateway_get(client, "", {"url": url}, "resolving the share link")

    if body.get("kind") == "file":
        f = body.get("file") or {}
        return {
            "kind": "file",
            "name": _safe_name(body.get("name") or f.get("name"), handle),
            "handle": body.get("handle") or handle,
            "files": [_normalise_file(f)] if f else [],
        }

    files = [_normalise_file(f) for f in (body.get("files") or [])]
    return {
        "kind": "folder",
        "name": _safe_name(body.get("name"), handle),
        "handle": body.get("handle") or handle,
        "files": files,
    }

def _node_size(node):
    return int(node.get("size") or node.get("s") or 0)

def _node_handle(node):
    return node.get("handle") or node.get("h") or ""

async def list_folder(client, handle, key, target="", target_kind=""):

    body = await _gateway_get(
        client, "/list", {"folder": handle, "key": key}, "listing the folder"
    )

    nodes = body.get("files") or []
    folders = {
        _node_handle(node): node
        for node in [*(body.get("folders") or []), *nodes]
        if _node_handle(node) and node.get("is_folder")
    }

    if target and target_kind == "file":
        files = [
            {
                "handle": _node_handle(node),
                "name": _safe_name(node.get("name"), _node_handle(node)),
                "path": "",
                "size": _node_size(node),
                "key_b64": node.get("key_b64") or "",
            }
            for node in nodes
            if not node.get("is_folder") and _node_handle(node) == target
        ]
        if not files:
            raise ValueError(f"file {target} is not in this Mega folder")
        return {"name": files[0]["name"], "files": files}

    files = []
    for node in nodes:
        if node.get("is_folder"):
            continue
        if target:
            path = _path_within(folders, node.get("parent") or "", target)
            if path is None:
                continue
        else:
            path = _safe_relpath(node.get("path"))
        files.append({
            "handle": _node_handle(node),
            "name": _safe_name(node.get("name"), _node_handle(node)),
            "path": path,
            "size": _node_size(node),
            "key_b64": node.get("key_b64") or "",
        })

    if not files:
        if target:
            raise ValueError(
                f"no downloadable files found in subfolder {target} "
                "of this Mega folder"
            )
        raise ValueError("no downloadable files found in this Mega folder")

    name = body.get("name")
    if target and target in folders:
        name = folders[target].get("name")

    return {"name": _safe_name(name, target or handle), "files": files}

async def file_cdn(client, folder_handle, file_handle):

    body = await _gateway_get(
        client,
        "/download",
        {"folder": folder_handle, "file": file_handle},
        "resolving the download URL",
    )
    if not body.get("cdn_url"):
        raise MegaApiError("gateway returned no CDN URL", "resolving the download URL")
    return body["cdn_url"], int(body.get("size") or 0)
