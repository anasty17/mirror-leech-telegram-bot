"""Minimal client for Mega's public API.

Only public links are supported, no login. The link key never leaves the
bot: node keys and names are decrypted locally, Mega only sees the handles.
"""

from asyncio import sleep
from base64 import b64decode, b64encode
from hashlib import pbkdf2_hmac, sha256
from hmac import compare_digest, new as hmac_new
from json import loads
from random import randint, uniform
from urllib.parse import unquote, urlparse

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .... import LOGGER
from ...ext_utils.exceptions import DirectDownloadLinkException

BLOCK = 16

API_URL = "https://g.api.mega.co.nz/cs"

_API_ATTEMPTS = 5

_MAX_RETRY_DELAY = 30

_RETRY_STATUSES = (408, 425, 429, 500, 502, 503, 504)

# https://github.com/meganz/sdk/blob/master/include/mega/types.h
_ERRORS = {
    -1: "internal error",
    -2: "invalid arguments",
    -3: "server busy",
    -4: "rate limited",
    -6: "too many requests",
    -8: "link expired",
    -9: "file or folder not found",
    -11: "access denied",
    -13: "incomplete upload",
    -14: "wrong decryption key",
    -16: "link blocked or taken down",
    -17: "transfer quota exceeded",
    -18: "temporarily unavailable",
}
_RETRY_CODES = (-3, -4, -6, -18)
_QUOTA_CODE = -17


class MegaApiError(Exception):
    def __init__(self, message, context=""):
        self.message = message
        super().__init__(f"{message} ({context})" if context else message)


class MegaQuotaError(MegaApiError):
    pass


def b64url_decode(value):
    value = (value or "").replace("-", "+").replace("_", "/").replace(",", "")
    return b64decode(value + "=" * (-len(value) % 4))


def b64url_encode(raw):
    return b64encode(raw).decode().replace("+", "-").replace("/", "_").rstrip("=")


def _aes_ctr(key, counter):
    return Cipher(algorithms.AES(key), modes.CTR(counter)).decryptor()


def ctr_stream(key, counter):
    return _aes_ctr(key, counter)


def counter_at(nonce, offset):
    return bytes(nonce[:8]) + (offset // BLOCK).to_bytes(8, "big")


def _fold_file_key(raw):
    if len(raw) < 32:
        raise ValueError(f"file key too short: {len(raw)} bytes")
    aes_key = bytes(a ^ b for a, b in zip(raw[:16], raw[16:32]))
    return aes_key, raw[16:24]


def key_from_node(node):
    return _fold_file_key(b64url_decode(node["key_b64"]))


def _ecb_decrypt(key, data):
    data = data[: len(data) - len(data) % BLOCK]
    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return dec.update(data) + dec.finalize()


def decrypt_attrs(at_b64, aes_key):
    data = b64url_decode(at_b64)
    data += b"\0" * (-len(data) % BLOCK)
    dec = Cipher(algorithms.AES(aes_key), modes.CBC(bytes(BLOCK))).decryptor()
    plain = (dec.update(data) + dec.finalize()).rstrip(b"\0")
    if not plain.startswith(b"MEGA{"):
        raise MegaApiError(_ERRORS[-14])
    return loads(plain[4:].decode("utf-8", "replace"))


_MEGA_DOMAINS = ("mega.nz", "mega.co.nz", "mega.io")


def is_mega_link(url):
    domain = (urlparse(url).hostname or "").lower()
    return any(domain == x or domain.endswith(f".{x}") for x in _MEGA_DOMAINS)


def _decrypt_password_link(data_b64, password, url):
    """#P! links: the real handle and key are encrypted with the password
    (PBKDF2-HMAC-SHA512, 100k rounds) and signed with HMAC-SHA256."""
    try:
        data = b64url_decode(data_b64)
    except:
        data = b""
    if len(data) < 2 or data[1] not in (0, 1):
        raise DirectDownloadLinkException(f"ERROR: Unrecognised Mega link: {url}")

    algorithm, node_type = data[0], data[1]
    key_len = 16 if node_type == 0 else 32
    if algorithm not in (1, 2) or len(data) != 40 + key_len + 32:
        raise DirectDownloadLinkException(
            f"ERROR: Unsupported Mega password link (algorithm {algorithm})"
        )

    signed, mac = data[: 40 + key_len], data[40 + key_len :]
    derived = pbkdf2_hmac("sha512", password.encode(), data[8:40], 100000, 64)
    mac_key = derived[32:]
    # algorithm 1 had key and message swapped in Mega's own code
    expected = (
        hmac_new(signed, mac_key, sha256).digest()
        if algorithm == 1
        else hmac_new(mac_key, signed, sha256).digest()
    )
    if not compare_digest(expected, mac):
        raise DirectDownloadLinkException("ERROR: Wrong password for this Mega link")

    key = bytes(a ^ b for a, b in zip(data[40 : 40 + key_len], derived[:key_len]))
    return {
        "kind": "folder" if node_type == 0 else "file",
        "handle": b64url_encode(data[2:8]),
        "key": b64url_encode(key),
    }


def parse_mega_link(url, password=""):
    parsed = urlparse(url)
    fragment = unquote(parsed.fragment or "").strip()
    segments = [s for s in (parsed.path or "").split("/") if s]

    if not fragment and "%23" in url:
        parsed = urlparse(url.replace("%23", "#", 1))
        fragment = unquote(parsed.fragment or "").strip()
        segments = [s for s in (parsed.path or "").split("/") if s]

    kind = handle = key = ""
    target = target_kind = ""

    if fragment.startswith("P!"):
        if not password:
            from ...ext_utils.help_messages import PASSWORD_ERROR_MESSAGE

            raise DirectDownloadLinkException(
                f"ERROR: {PASSWORD_ERROR_MESSAGE}".format(url)
            )
        return _decrypt_password_link(fragment[2:], password, url)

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


def _retry_delay(attempt, retry_after=None):
    if retry_after:
        try:
            return min(float(retry_after), _MAX_RETRY_DELAY) + uniform(0, 1.5)
        except (TypeError, ValueError):
            pass
    return min(2**attempt, _MAX_RETRY_DELAY) + uniform(0, 1.5)


def _error(code, context):
    message = _ERRORS.get(code, f"Mega error {code}")
    if code == _QUOTA_CODE:
        return MegaQuotaError(message, context)
    return MegaApiError(message, context)


async def _api_attempt(client, command, folder, context, attempt):
    """Return (result, retry_reason, delay)."""
    params = {"id": randint(0, 0xFFFFFFFF)}
    if folder:
        params["n"] = folder
    try:
        resp = await client.post(API_URL, params=params, json=[command])
        if resp.status_code in _RETRY_STATUSES:
            delay = _retry_delay(attempt, resp.headers.get("Retry-After"))
            return None, f"API returned HTTP {resp.status_code}", delay
        if resp.status_code != 200:
            raise MegaApiError(f"API returned HTTP {resp.status_code}", context)
        body = resp.json()
    except MegaApiError:
        raise
    except Exception as e:
        reason = f"API unreachable ({e.__class__.__name__}: {e})"
        return None, reason, _retry_delay(attempt)

    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, int) and body < 0:
        if body in _RETRY_CODES:
            return None, _ERRORS[body], _retry_delay(attempt)
        raise _error(body, context)
    if not isinstance(body, dict):
        raise MegaApiError("unexpected API response", context)
    return body, None, None


async def _api(client, command, context, folder=None):
    reason = "unknown error"
    for attempt in range(1, _API_ATTEMPTS + 1):
        body, reason, delay = await _api_attempt(
            client, command, folder, context, attempt
        )
        if body is not None:
            return body
        if attempt == _API_ATTEMPTS:
            break
        LOGGER.info(
            f"Mega API: {reason} while {context}, retrying in "
            f"{delay:.1f}s [{attempt}/{_API_ATTEMPTS}]"
        )
        await sleep(delay)
    raise MegaApiError(f"{reason} after {_API_ATTEMPTS} attempts", context)


def _download_url(body, context):
    if isinstance(code := body.get("e"), int) and code < 0:
        raise _error(code, context)
    url = body.get("g")
    if isinstance(url, list):
        url = url[0] if url else ""
    if not url or not isinstance(url, str):
        raise MegaApiError("Mega returned no download URL", context)
    return url


async def resolve_link(client, kind, handle, key):
    """Public file link -> name, size, key and a fresh download URL."""
    context = "resolving the file link"
    if kind != "file":
        raise MegaApiError("resolve_link only handles file links", context)
    try:
        aes_key, nonce = _fold_file_key(b64url_decode(key))
    except ValueError as e:
        raise MegaApiError(f"invalid file key: {e}", context) from e

    body = await _api(client, {"a": "g", "g": 1, "ssl": 2, "p": handle}, context)
    url = _download_url(body, context)
    name = decrypt_attrs(body.get("at", ""), aes_key).get("n")
    name = _safe_name(name, handle)
    return {
        "kind": "file",
        "name": name,
        "handle": handle,
        "files": [
            {
                "handle": handle,
                "name": name,
                "path": "",
                "size": int(body.get("s") or 0),
                "aes_key": aes_key,
                "nonce": nonce,
                "cdn_url": url,
            }
        ],
    }


def _node_key(node, master_key):
    """Decrypt a node key with the share key; None if it isn't ours."""
    for part in str(node.get("k") or "").split("/"):
        _, sep, enc = part.partition(":")
        if not sep or not enc:
            continue
        try:
            raw = _ecb_decrypt(master_key, b64url_decode(enc))
        except:
            continue
        if raw:
            return raw
    return None


def _decode_nodes(nodes, master_key):
    decoded = {}
    for node in nodes:
        handle = node.get("h")
        kind = node.get("t")
        if not handle or kind not in (0, 1):
            continue
        raw = _node_key(node, master_key)
        if raw is None:
            continue
        try:
            if kind == 0:
                aes_key, nonce = _fold_file_key(raw)
            else:
                aes_key, nonce = raw[:16], b""
            name = decrypt_attrs(node.get("a", ""), aes_key).get("n")
        except Exception as e:
            LOGGER.warning(f"Mega: could not decrypt node {handle}: {e}")
            continue
        decoded[handle] = {
            "handle": handle,
            "is_folder": kind == 1,
            "parent": node.get("p") or "",
            "name": _safe_name(name, handle),
            "size": int(node.get("s") or 0),
            "aes_key": aes_key,
            "nonce": nonce,
        }
    return decoded


def _path_to(nodes, parent, stop):
    """Folder path from `stop` (excluded) down to `parent`, or None if the
    node is not below `stop`."""
    segments = []
    node = parent
    for _ in range(len(nodes) + 1):
        if node == stop:
            return "/".join(reversed(segments))
        folder = nodes.get(node)
        if not folder or not folder["is_folder"]:
            return None
        segments.append(folder["name"])
        node = folder["parent"]
    return None


async def list_folder(client, handle, key, target="", target_kind=""):
    context = "listing the folder"
    master_key = b64url_decode(key)
    if len(master_key) != 16:
        raise MegaApiError("invalid folder key", context)

    body = await _api(client, {"a": "f", "c": 1, "r": 1, "ca": 1}, context, handle)
    nodes = _decode_nodes(body.get("f") or [], master_key)
    if not nodes:
        raise MegaApiError(_ERRORS[-14], context)

    roots = [n for n in nodes.values() if n["is_folder"] and n["parent"] not in nodes]
    root = roots[0]["handle"] if roots else ""

    def item(node, path):
        return {
            "handle": node["handle"],
            "name": node["name"],
            "path": path,
            "size": node["size"],
            "aes_key": node["aes_key"],
            "nonce": node["nonce"],
        }

    if target and target_kind == "file":
        node = nodes.get(target)
        if not node or node["is_folder"]:
            raise ValueError(f"file {target} is not in this Mega folder")
        return {"name": node["name"], "files": [item(node, "")]}

    stop = target or root
    if target and not (nodes.get(target) or {}).get("is_folder"):
        raise ValueError(f"subfolder {target} is not in this Mega folder")

    files = []
    for node in nodes.values():
        if node["is_folder"]:
            continue
        path = _path_to(nodes, node["parent"], stop)
        if path is not None:
            files.append(item(node, path))

    if not files:
        if target:
            raise ValueError(
                f"no downloadable files found in subfolder {target} "
                "of this Mega folder"
            )
        raise ValueError("no downloadable files found in this Mega folder")

    files.sort(key=lambda f: (f["path"], f["name"]))
    name = nodes[stop]["name"] if stop in nodes else handle
    return {"name": _safe_name(name, stop or handle), "files": files}


async def file_cdn(client, folder_handle, file_handle):
    context = "getting the download URL"
    body = await _api(
        client, {"a": "g", "g": 1, "ssl": 2, "n": file_handle}, context, folder_handle
    )
    return _download_url(body, context), int(body.get("s") or 0)
