"""HTTP access to public preview pages only.

The fetcher refuses any URL that is not `https://t.me/s/<handle>[?before=<id>]`,
so photos, videos and documents (PDF etc.) can never be downloaded by this tool.

Every worker thread keeps its own `http.client.HTTPSConnection`, so the pages of
one channel — and the next channel the thread picks up — travel over the same TCP
and TLS session instead of paying a handshake per page. The connection is only
trusted while it answers: a keep-alive socket that the server or a proxy closed
behind our back, and a body cut short of its `Content-Length`, make the fetcher
drop that thread's connection and try the page once more on a fresh one.

A proxy in `HTTPS_PROXY` / `https_proxy` is used as a CONNECT tunnel (`NO_PROXY`
is honoured) and the proxy URL's credentials become `Proxy-Authorization`. A CA
bundle in `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` is honoured as before.
"""

from __future__ import annotations

import base64
import http.client
import os
import re
import ssl
import threading
import time
import weakref
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
ALLOWED_URL = re.compile(r"^https://t\.me/s/[A-Za-z0-9_]{3,64}(\?before=\d+)?$")
MAX_HTML_BYTES = 4 * 1024 * 1024
DEFAULT_HTTPS_PORT = 443
READ_CHUNK = 64 * 1024
REDIRECT_CODES = (301, 302, 303, 307, 308)
REQUEST_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "ko,en;q=0.8",
    "Connection": "keep-alive",
}


class FetchError(Exception):
    """A failed page request, with a stable `code` (the CLI shows it to the operator).

    `retryable` means the next attempt may work. `retry_after` is the wait before
    it: a number is a server hint (0 meaning the usual 5 s, at most 60 s), while
    `None` retries at once — that attempt was made on a connection we had already
    opened ourselves and know to be dead (a keep-alive socket the other end closed,
    or a body that stopped short of its Content-Length), so waiting cannot help.
    """

    def __init__(self, code: str, detail: str = "", retryable: bool = False,
                 retry_after: Optional[float] = 0.0):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after

    @property
    def immediate(self) -> bool:
        return self.retry_after is None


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


def _ssl_context() -> ssl.SSLContext:
    cafile = os.environ.get("SSL_CERT_FILE") or os.environ.get("REQUESTS_CA_BUNDLE")
    if cafile and os.path.isfile(cafile):
        return ssl.create_default_context(cafile=cafile)
    return ssl.create_default_context()


# ---------------------------------------------------------------------------
# proxy
# ---------------------------------------------------------------------------

def _environment_proxies(env=None) -> Dict[str, str]:
    """`*_proxy` variables in the environment, keyed without the suffix.

    Same reading as `urllib.request.getproxies_environment()`: either case of the
    name works, and an empty value means the setting is off.
    """
    env = os.environ if env is None else env
    proxies: Dict[str, str] = {}
    for key, value in env.items():
        name = key.lower()
        if not name.endswith("_proxy"):
            continue
        name = name[:-len("_proxy")]
        text = (value or "").strip()
        if text:
            proxies[name] = text
        else:
            proxies.pop(name, None)
    return proxies


def parse_proxy_url(raw: str) -> Tuple[str, int, Optional[str]]:
    """`scheme://user:pass@host:port` → (host, port, 'Basic …' or None)."""
    text = raw if "://" in raw else "http://" + raw
    parts = urllib.parse.urlsplit(text)
    host = parts.hostname
    if not host:
        # Never put the raw proxy URL in the error: it may carry
        # user:password credentials, and errors end up in logs/reports.
        raise FetchError("proxy_invalid", "proxy URL has no host")
    try:
        port = parts.port
    except ValueError:
        raise FetchError("proxy_invalid", "proxy URL has an invalid port") from None
    auth = None
    if parts.username is not None:
        user = urllib.parse.unquote(parts.username)
        password = urllib.parse.unquote(parts.password or "")
        token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        auth = "Basic " + token
    if port is None:
        port = DEFAULT_HTTPS_PORT if (parts.scheme or "").lower() == "https" else 80
    return host, port, auth


def proxy_for(host: str, proxies: Optional[Dict[str, str]] = None
              ) -> Optional[Tuple[str, int, Optional[str]]]:
    """The proxy that reaches `host`, as (host, port, authorization), or None.

    Only `https_proxy` applies, as with `urllib` before it: an `http_proxy` is for
    plain-HTTP requests and this tool only speaks HTTPS. `no_proxy` wins over it.
    """
    proxies = _environment_proxies() if proxies is None else proxies
    raw = proxies.get("https")
    if not raw:
        return None
    if urllib.request.proxy_bypass_environment(host, proxies):
        return None
    return parse_proxy_url(raw)


def _describe(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


# ---------------------------------------------------------------------------
# fetcher
# ---------------------------------------------------------------------------

class HttpFetcher:
    """Polite fetcher: requests to t.me start at least `interval` seconds apart.

    Several channels are read at once (one thread each), so the gap is kept by a
    lock around the start time: the threads queue for their turn instead of all
    hitting Telegram together. The interval is the whole host's pacing, not one
    per channel; at the default 0.25 s the collector asks for at most 4 pages a
    second, well inside what the public preview pages tolerate, while a day of
    30 channels finishes in well under a minute.

    Each thread reuses its own connection (`threading.local()`), so a channel's
    second page costs one request instead of a TCP+TLS handshake as well. Pages
    are still requested one after another on a connection — never two at once.

    Use it as a context manager, or call `close()`, to release every open
    connection (the fetcher is not usable afterwards).
    """

    def __init__(self, timeout: float = 20.0, interval: float = 0.25, retries: int = 1,
                 sleep: Callable[[float], None] = time.sleep, ssl_context: Optional[ssl.SSLContext] = None,
                 max_total_seconds: float = 90.0,
                 clock: Callable[[], float] = time.monotonic):
        self.timeout = timeout
        self.interval = interval
        self.retries = retries
        self.sleep = sleep
        # One page, start to finish — pacing wait, attempts, retry sleep
        # and a trickling body included — never takes longer than this,
        # so a channel walk's deadline is only ever overshot by a
        # bounded amount. ``timeout`` alone bounds one socket operation.
        self.max_total_seconds = max_total_seconds
        self.clock = clock
        self._context = ssl_context or _ssl_context()
        self._last = 0.0
        self._pace = threading.Lock()
        self._local = threading.local()
        # Every connection this fetcher opened, with the thread that owns it: what
        # close() has to release, and what lets a finished worker thread's socket
        # be closed when the next run starts (the `loop` command keeps one fetcher).
        self._open: List[Tuple[weakref.ref, http.client.HTTPSConnection]] = []
        self._open_lock = threading.Lock()
        self._closed = False

    # -- public ------------------------------------------------------------

    def get(self, url: str) -> Response:
        if self._closed:
            raise FetchError("fetcher_closed", url)
        if not ALLOWED_URL.match(url):
            raise FetchError("url_not_allowed", url)
        deadline = self.clock() + self.max_total_seconds
        attempt = 0
        while True:
            if self.clock() >= deadline:
                raise FetchError("fetch_deadline", url)
            self._pace_wait(deadline)
            try:
                return self._get_once(url, deadline)
            except FetchError as exc:
                if not exc.retryable or attempt >= self.retries:
                    raise
                attempt += 1
                if not exc.immediate:
                    wait = min(max(exc.retry_after or 0.0, 5.0), 60.0)
                    if self.clock() + wait >= deadline:
                        raise FetchError("fetch_deadline", url) from None
                    self.sleep(wait)

    def close(self) -> None:
        """Close every connection this fetcher opened, on every thread."""
        self._closed = True
        with self._open_lock:
            connections = [conn for _, conn in self._open]
            self._open.clear()
        for conn in connections:
            self._close_quietly(conn)
        self._forget_local()

    def __enter__(self) -> "HttpFetcher":
        return self

    def __exit__(self, *exc) -> bool:
        self.close()
        return False

    # -- pacing ------------------------------------------------------------

    def _pace_wait(self, deadline: Optional[float] = None) -> None:
        with self._pace:
            wait = self.interval - (self.clock() - self._last)
            if deadline is not None:
                wait = min(wait, max(0.0, deadline - self.clock()))
            if wait > 0:
                self.sleep(wait)
            self._last = self.clock()

    # -- one attempt -------------------------------------------------------

    def _get_once(self, url: str, deadline: Optional[float] = None) -> Response:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        port = parts.port or DEFAULT_HTTPS_PORT
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        timeout = self.timeout
        if deadline is not None:
            timeout = min(timeout, max(0.1, deadline - self.clock()))
        conn = self._connection(host, port, timeout)
        # A socket already open from an earlier page is expected to work; when it
        # does not, the other end dropped it while it sat idle, so a fresh one can
        # be tried at once.
        reused = conn.sock is not None
        retry_after: Optional[float] = None if reused else 0.0
        try:
            conn.request("GET", path, headers=REQUEST_HEADERS)
            response = conn.getresponse()
            status = response.status
            content_type = response.headers.get("Content-Type", "") or ""
            body = self._read_body(response, deadline)
        except FetchError:
            self._drop(conn)          # fetch_deadline mid-body: socket is mid-page
            raise
        except http.client.IncompleteRead as exc:
            # A page that stops short of its Content-Length is worth one more try at
            # once: what cut it off says nothing about the server's willingness to answer.
            self._drop(conn)
            raise FetchError("truncated", f"body cut off ({_describe(exc)})",
                             retryable=True, retry_after=None) from None
        except (OSError, http.client.HTTPException) as exc:
            self._drop(conn)
            raise FetchError("network", _describe(exc), retryable=True,
                             retry_after=retry_after) from None

        if status in REDIRECT_CODES:
            # t.me/s/<x> redirects to t.me/<x> when there is no public preview.
            self._drop(conn)
            raise FetchError("preview_unavailable", f"redirect {status}")
        if status != 200:
            retry_after_header = 0.0
            try:
                retry_after_header = float(response.headers.get("Retry-After", "0"))
            except (TypeError, ValueError):
                pass
            self._drop(conn)
            raise FetchError(f"http_{status}", url, retryable=status == 429 or status >= 500,
                             retry_after=retry_after_header)
        if len(body) > MAX_HTML_BYTES:
            self._drop(conn)          # the rest of the page is still on the socket
            raise FetchError("page_too_large", url)
        if "text/html" not in content_type.lower():
            raise FetchError("not_html", content_type)
        return Response(url=url, final_url=url, status=status, content_type=content_type,
                        body=body.decode("utf-8", errors="replace"))

    def _read_body(self, response: http.client.HTTPResponse,
                   deadline: Optional[float] = None) -> bytes:
        """Read the body up to MAX_HTML_BYTES + 1, and refuse a body that stops early.

        `response.read(n)` returns b"" when the socket ends before the promised
        number of bytes; `response.length` then still holds what is missing, which
        is how a truncated page is told apart from a short one.
        """
        limit = MAX_HTML_BYTES + 1
        chunks = []
        total = 0
        while total < limit:
            if deadline is not None and self.clock() >= deadline:
                # A body trickling in under the per-read timeout still
                # has to finish inside the page's total budget.
                raise FetchError("fetch_deadline", "body still arriving")
            chunk = response.read(min(READ_CHUNK, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        body = b"".join(chunks)
        if total <= MAX_HTML_BYTES and getattr(response, "length", None):
            raise http.client.IncompleteRead(body, response.length)
        return body

    # -- connections -------------------------------------------------------

    def _connection(self, host: str, port: int,
                    timeout: Optional[float] = None) -> http.client.HTTPSConnection:
        """This thread's connection to `host`, opened if it has none that fits."""
        proxy = proxy_for(host)
        key = (host, port, proxy)
        local = self._local
        conn = getattr(local, "conn", None)
        if conn is not None and getattr(local, "key", None) == key:
            if timeout is not None:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            return conn
        if conn is not None:
            self._drop(conn)
        conn = self._open_connection(host, port, proxy, timeout)
        self._register(conn, host)
        local.conn, local.key = conn, key
        return conn

    def _open_connection(self, host: str, port: int,
                         proxy: Optional[Tuple[str, int, Optional[str]]],
                         timeout: Optional[float] = None) -> http.client.HTTPSConnection:
        timeout = self.timeout if timeout is None else timeout
        if proxy is None:
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._context)
        proxy_host, proxy_port, authorization = proxy
        conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout,
                                           context=self._context)
        headers = {"Proxy-Authorization": authorization} if authorization else None
        conn.set_tunnel(host, port, headers=headers)
        return conn

    def _register(self, conn, host: str) -> None:
        """Keep the new connection, releasing those of worker threads that are gone."""
        thread = weakref.ref(threading.current_thread())
        gone = []
        with self._open_lock:
            if self._closed:
                self._close_quietly(conn)
                raise FetchError("fetcher_closed", host)
            still_alive = []
            for owner, kept in self._open:
                (still_alive if owner() is not None else gone).append((owner, kept))
            still_alive.append((thread, conn))
            self._open[:] = still_alive
        for _, dead in gone:
            self._close_quietly(dead)

    def _drop(self, conn) -> None:
        """Close a connection that must not be used again and forget it."""
        self._close_quietly(conn)
        with self._open_lock:
            self._open[:] = [(owner, kept) for owner, kept in self._open if kept is not conn]
        local = self._local
        if getattr(local, "conn", None) is conn:
            local.conn = None
            local.key = None

    def _forget_local(self) -> None:
        local = self._local
        local.conn = None
        local.key = None

    @staticmethod
    def _close_quietly(conn) -> None:
        try:
            conn.close()
        except Exception:            # a socket that is already gone is fine
            pass
