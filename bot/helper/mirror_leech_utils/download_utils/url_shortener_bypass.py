"""URL shortener bypassers.

Each handler resolves a shortened URL back to its underlying target URL.
Handlers are pure resolvers: input a shortened URL, output the target URL
string (or raise DirectDownloadLinkException). The caller in
direct_link_generator.py is responsible for re-dispatching the returned URL
through the regular host handlers.
"""

from re import search
from urllib.parse import parse_qs, urljoin, urlparse

from curl_cffi import requests as cffi_requests

from ...ext_utils.exceptions import DirectDownloadLinkException


_OUO_DOMAINS = ("ouo.io", "ouo.press")

_CSRF_PATTERN = (
    r'<input[^>]*\bname="_token"[^>]*\bvalue="([^"]*)"'
    r'|<input[^>]*\bvalue="([^"]*)"[^>]*\bname="_token"'
)


def _is_ouo(domain):
    return any(domain == d or domain.endswith(f".{d}") for d in _OUO_DOMAINS)


def is_url_shortener(domain):
    return _is_ouo(domain.lower()) if domain else False


def bypass_shortener(link):
    domain = (urlparse(link).hostname or "").lower()
    if _is_ouo(domain):
        return _ouo(link)
    raise DirectDownloadLinkException(f"ERROR: No bypasser for {domain}")


def _extract_csrf(html):
    m = search(_CSRF_PATTERN, html)
    return next((g for g in m.groups() if g), "") if m else ""


def _ouo(link):
    """Resolve ouo.io / ouo.press shortlinks.

    Three-step CSRF dance: GET landing → POST /go/<id> → POST /xreallcygo/<id>.
    Cloudflare fronts ouo.io and fingerprints both TLS ClientHello and HTTP/2
    SETTINGS, so curl_cffi's chrome impersonation is required — stdlib
    requests/httpx gets 403.
    """
    parsed = urlparse(link)
    # ouo.io/qs/<id>?s=<target> already carries the target
    if target := parse_qs(parsed.query).get("s", [""])[0]:
        if urlparse(target).scheme in ("http", "https"):
            return target

    parsed = parsed._replace(scheme="https", netloc="ouo.io")
    normalized = parsed.geturl()
    short_id = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    if not short_id:
        raise DirectDownloadLinkException("ERROR: ouo: empty id segment")

    base = "https://ouo.io"
    go_url = f"{base}/go/{short_id}"
    final_url = f"{base}/xreallcygo/{short_id}"

    try:
        with cffi_requests.Session(impersonate="chrome136", timeout=30) as s:
            r1 = s.get(normalized, allow_redirects=True)
            if r1.status_code == 403:
                raise DirectDownloadLinkException(
                    "ERROR: ouo.io blocked the request (403)"
                )
            tok1 = _extract_csrf(r1.text)
            if not tok1:
                raise DirectDownloadLinkException(
                    f"ERROR: ouo: _token not found on initial page (status={r1.status_code})"
                )

            r2 = s.post(
                go_url,
                data={"_token": tok1, "x-token": "", "v-token": "vm"},
                headers={"Origin": base, "Referer": normalized},
                allow_redirects=False,
            )
            if r2.status_code == 403:
                raise DirectDownloadLinkException(
                    "ERROR: ouo.io blocked the request (403)"
                )
            if r2.status_code != 200:
                raise DirectDownloadLinkException(
                    f"ERROR: ouo: /go/ status {r2.status_code}"
                )
            tok2 = _extract_csrf(r2.text)
            if not tok2:
                raise DirectDownloadLinkException(
                    "ERROR: ouo: _token not found on /go/ page"
                )

            r3 = s.post(
                final_url,
                data={"_token": tok2, "x-token": ""},
                headers={"Origin": base, "Referer": go_url},
                allow_redirects=False,
            )
            location = r3.headers.get("Location", "")
            if r3.status_code != 302 or not location:
                raise DirectDownloadLinkException(
                    f"ERROR: ouo: /xreallcygo/ status {r3.status_code} (location={location!r})"
                )
            return urljoin(final_url, location)
    except DirectDownloadLinkException:
        raise
    except Exception as e:
        raise DirectDownloadLinkException(f"ERROR: ouo bypass failed: {e}") from e
