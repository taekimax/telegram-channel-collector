"""HTTP access to public preview pages only.

The fetcher refuses any URL that is not `https://t.me/s/<handle>[?before=<id>]`,
so photos, videos and documents (PDF etc.) can never be downloaded by this tool.
It honours HTTPS_PROXY / https_proxy and SSL_CERT_FILE from the environment.
"""

from __future__ import annotations

import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Optional

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
ALLOWED_URL = re.compile(r"^https://t\.me/s/[A-Za-z0-9_]{3,64}(\?before=\d+)?$")
MAX_HTML_BYTES = 4 * 1024 * 1024


class FetchError(Exception):
    def __init__(self, code: str, detail: str = "", retryable: bool = False, retry_after: float = 0.0):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass
class Response:
    url: str
    final_url: str
    status: int
    content_type: str
    body: str


def preview_url(handle: str, before: Optional[int] = None) -> str:
    if before is None:
        return f"https://t.me/s/{handle}"
    return f"https://t.me/s/{handle}?before={int(before)}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _ssl_context() -> ssl.SSLContext:
    cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    if cafile and os.path.isfile(cafile):
        return ssl.create_default_context(cafile=cafile)
    return ssl.create_default_context()


class HttpFetcher:
    """Polite fetcher: requests to t.me start at least `interval` seconds apart.

    Several channels are read at once (one thread each), so the gap is kept by a
    lock around the start time: the threads queue for their turn instead of all
    hitting Telegram together. The interval is the whole host's pacing, not one
    per channel; at the default 0.25 s the collector asks for at most 4 pages a
    second, well inside what the public preview pages tolerate, while a day of
    30 channels finishes in well under a minute.
    """

    def __init__(self, timeout: float = 20.0, interval: float = 0.25, retries: int = 1,
                 sleep: Callable[[float], None] = time.sleep):
        self.timeout = timeout
        self.interval = interval
        self.retries = retries
        self.sleep = sleep
        self._last = 0.0
        self._pace = threading.Lock()
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(),  # reads *_proxy environment variables
            urllib.request.HTTPSHandler(context=_ssl_context()),
            _NoRedirect(),
        )

    def get(self, url: str) -> Response:
        if not ALLOWED_URL.match(url):
            raise FetchError("url_not_allowed", url)
        attempt = 0
        while True:
            with self._pace:
                wait = self.interval - (time.monotonic() - self._last)
                if wait > 0:
                    self.sleep(wait)
                self._last = time.monotonic()
            try:
                return self._get_once(url)
            except FetchError as exc:
                if not exc.retryable or attempt >= self.retries:
                    raise
                attempt += 1
                self.sleep(min(max(exc.retry_after, 5.0), 60.0))

    def _get_once(self, url: str) -> Response:
        request = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "ko,en;q=0.8",
        })
        try:
            with self._opener.open(request, timeout=self.timeout) as resp:
                body = resp.read(MAX_HTML_BYTES + 1)
                status = resp.status
                ctype = resp.headers.get("Content-Type", "")
                final = resp.geturl()
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308):
                # t.me/s/<x> redirects to t.me/<x> when there is no public preview.
                raise FetchError("preview_unavailable", f"redirect {exc.code}")
            retry_after = 0.0
            try:
                retry_after = float(exc.headers.get("Retry-After", "0"))
            except (TypeError, ValueError):
                pass
            retryable = exc.code == 429 or exc.code >= 500
            raise FetchError(f"http_{exc.code}", url, retryable=retryable, retry_after=retry_after)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise FetchError("network", str(getattr(exc, "reason", exc)), retryable=True)
        if len(body) > MAX_HTML_BYTES:
            raise FetchError("page_too_large", url)
        if "text/html" not in ctype.lower():
            raise FetchError("not_html", ctype)
        return Response(url=url, final_url=final, status=status, content_type=ctype,
                        body=body.decode("utf-8", errors="replace"))
