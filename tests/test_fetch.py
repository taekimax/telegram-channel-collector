"""The fetcher on a real socket: connection reuse, proxy tunnel, and cut-off bodies.

The pages come from a loopback HTTPS server (`tests/localsrv.py`), so no test
reaches Telegram. The fetcher's own URL whitelist is what points it at t.me, so
each test swaps that pattern for the loopback address; everything below it —
connection reuse, the proxy tunnel, the retry — is the code that runs in
production.
"""

import base64
import os
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tgcollect import fetch as fetch_module
from tgcollect.fetch import FetchError, HttpFetcher, _environment_proxies, parse_proxy_url

from .localsrv import (Close, ConnectProxy, TinyServer, generate_certificate, html_response,
                       short_response)

LOCAL_URL = re.compile(r"^https://127\.0\.0\.1:\d+/s/[A-Za-z0-9_]{3,64}(\?before=\d+)?$")
BODY = "<html><body><div class=\"tgme_widget_message_text\">한국어 본문입니다</div></body></html>".encode()
TEXT = BODY.decode()

_CERT_DIR = None
CERT = KEY = None


def setUpModule():
    global _CERT_DIR, CERT, KEY
    _CERT_DIR = tempfile.TemporaryDirectory()
    try:
        CERT, KEY = generate_certificate(_CERT_DIR.name)
    except (OSError, Exception) as exc:          # no openssl: the TLS tests cannot run
        _CERT_DIR.cleanup()
        _CERT_DIR = None
        raise unittest.SkipTest(f"no test certificate: {exc}")


def tearDownModule():
    if _CERT_DIR is not None:
        _CERT_DIR.cleanup()


def serve_pages(server, request_line, connection_index, request_index):
    return html_response(BODY)


class FetchTestBase(unittest.TestCase):
    def setUp(self):
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()

    def server(self, handler=serve_pages) -> TinyServer:
        server = TinyServer(CERT, KEY, handler)
        self.servers.append(server)
        return server

    def proxy(self) -> ConnectProxy:
        proxy = ConnectProxy()
        self.servers.append(proxy)
        return proxy

    def environment(self, **extra):
        """A clean proxy environment that trusts the test certificate.

        Both spellings of a variable would fight (whichever the environment
        lists last wins), so every spelling is set to the same value: empty
        in the base, and a test's setting mirrored into the other case.
        A host environment that carries e.g. NO_PROXY=127.0.0.1 must not
        leak into the proxy tests.
        """
        env = {"https_proxy": "", "http_proxy": "", "no_proxy": "", "SSL_CERT_FILE": CERT}
        env.update(extra)
        for name in ("https_proxy", "http_proxy", "no_proxy"):
            if name in extra:
                env[name.upper()] = extra[name]
            elif name.upper() in extra:
                env[name] = extra[name.upper()]
            else:
                env[name.upper()] = ""
        return mock.patch.dict(os.environ, env)

    def fetcher(self, **kwargs) -> HttpFetcher:
        kwargs.setdefault("interval", 0.0)
        kwargs.setdefault("timeout", 5.0)
        with self.environment():
            return HttpFetcher(**kwargs)

    def get(self, url, **kwargs):
        kwargs.setdefault("interval", 0.0)
        kwargs.setdefault("timeout", 5.0)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with HttpFetcher(**kwargs) as fetcher:
                return fetcher.get(url)


class UrlWhitelistTest(unittest.TestCase):
    """Only public preview pages are ever opened — no connection is made here."""

    def test_only_preview_pages_are_allowed(self):
        fetcher = HttpFetcher()
        self.addCleanup(fetcher.close)
        for url in ("https://t.me/chan/1", "http://t.me/s/chan", "https://t.me/s/ab",
                    "https://t.me/s/chan?before=1&x=2", "https://evil.example/s/chan",
                    "https://t.me.evil.example/s/chan"):
            with self.assertRaises(FetchError) as caught:
                fetcher.get(url)
            self.assertEqual(caught.exception.code, "url_not_allowed", url)

    def test_allowed_shape_is_unchanged(self):
        for url in ("https://t.me/s/bornlupin", "https://t.me/s/some_channel?before=12345"):
            self.assertTrue(fetch_module.ALLOWED_URL.match(url), url)

    def test_closed_fetcher_refuses_work(self):
        fetcher = HttpFetcher()
        fetcher.close()
        with self.assertRaises(FetchError) as caught:
            fetcher.get("https://t.me/s/bornlupin")
        self.assertEqual(caught.exception.code, "fetcher_closed")


class KeepAliveTest(FetchTestBase):
    def test_pages_share_one_connection(self):
        server = self.server()
        fetcher = self.fetcher()
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            for _ in range(3):
                response = fetcher.get(server.url)
                self.assertEqual((response.status, response.body), (200, TEXT))
        self.assertEqual(server.connections, 1)
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(server.requests[1][1], 2)          # second request, same connection

    def test_pacing_keeps_requests_apart(self):
        server = self.server()
        fetcher = self.fetcher(interval=0.2)
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            started = _monotonic()
            for _ in range(3):
                fetcher.get(server.url)
            elapsed = _monotonic() - started
        self.assertGreaterEqual(elapsed, 0.4)               # two gaps of 0.2 s

    def test_each_thread_keeps_its_own_connection(self):
        server = self.server()
        fetcher = self.fetcher()
        self.addCleanup(fetcher.close)

        def work(_):
            for _ in range(2):
                fetcher.get(server.url)

        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(work, range(2)))
        self.assertEqual(server.connections, 2)
        self.assertEqual(len(server.requests), 4)

    def test_query_string_reaches_the_server(self):
        server = self.server()
        fetcher = self.fetcher()
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            fetcher.get(server.url + "?before=777")
        self.assertEqual(server.requests[0][2], "GET /s/chan?before=777 HTTP/1.1")

    def test_connections_of_finished_threads_are_released(self):
        """`loop` keeps one fetcher, so a run's worker threads must not leave sockets behind."""
        server = self.server()
        fetcher = self.fetcher()
        self.addCleanup(fetcher.close)

        def work(_):
            self.assertEqual(fetcher.get(server.url).status, 200)

        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with ThreadPoolExecutor(max_workers=1) as pool:
                list(pool.map(work, range(1)))
            with ThreadPoolExecutor(max_workers=1) as pool:
                list(pool.map(work, range(1)))
        self.assertEqual(server.connections, 2)
        self.assertTrue(server.wait_for_closed_connections(1),
                        "the finished worker's socket stayed open")
        self.assertFalse(server.wait_for_closed_connections(2, timeout=0.2))

    def test_close_releases_the_connection(self):
        server = self.server()
        fetcher = self.fetcher()
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            fetcher.get(server.url)
        fetcher.close()
        self.assertTrue(server.wait_for_closed_connections(1), "server still had the socket")
        with self.assertRaises(FetchError):
            fetcher.get(server.url)

    def test_context_manager_closes(self):
        server = self.server()
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with HttpFetcher(interval=0, timeout=5) as fetcher:
                self.assertEqual(fetcher.get(server.url).status, 200)
        self.assertTrue(server.wait_for_closed_connections(1))
        self.assertTrue(fetcher._closed)


class ProxyTest(FetchTestBase):
    def test_tunnel_carries_pages_and_credentials(self):
        server = self.server()
        proxy = self.proxy()
        fetcher = self.fetcher()
        self.addCleanup(fetcher.close)
        proxy_url = f"http://user:secret@127.0.0.1:{proxy.port}"
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), \
                self.environment(https_proxy=proxy_url):
            first = fetcher.get(server.url)
            second = fetcher.get(server.url)
        self.assertEqual((first.body, second.body), (TEXT, TEXT))
        # one tunnel for both pages: the keep-alive connection lives inside it
        self.assertEqual(len(proxy.tunnels), 1)
        target, headers = proxy.tunnels[0]
        self.assertEqual(target, f"127.0.0.1:{server.port}")
        expected = "Basic " + base64.b64encode(b"user:secret").decode("ascii")
        self.assertEqual(headers.get("proxy-authorization"), expected)

    def test_proxy_without_credentials_sends_no_authorization(self):
        server = self.server()
        proxy = self.proxy()
        fetcher = self.fetcher()
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), \
                self.environment(HTTPS_PROXY=f"127.0.0.1:{proxy.port}"):
            self.assertEqual(fetcher.get(server.url).status, 200)
        target, headers = proxy.tunnels[0]
        self.assertEqual(target, f"127.0.0.1:{server.port}")
        self.assertNotIn("proxy-authorization", headers)

    def test_no_proxy_connects_directly(self):
        server = self.server()
        fetcher = self.fetcher()
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), \
                self.environment(https_proxy="http://127.0.0.1:9", no_proxy="127.0.0.1"):
            self.assertEqual(fetcher.get(server.url).status, 200)

    def test_proxy_url_without_scheme_reads_as_http(self):
        self.assertEqual(parse_proxy_url("127.0.0.1:3128"), ("127.0.0.1", 3128, None))
        self.assertEqual(parse_proxy_url("https://proxy.example"), ("proxy.example", 443, None))
        self.assertEqual(parse_proxy_url("http://u%40x:p%3Aw@proxy.example:8080")[2],
                         "Basic " + base64.b64encode(b"u@x:p:w").decode("ascii"))
        with self.assertRaises(FetchError):
            parse_proxy_url("https://:8080")

    def test_one_page_has_a_total_time_cap(self):
        # Pacing + attempts + retry sleep together never exceed
        # max_total_seconds: a 60 s Retry-After inside a 10 s budget
        # fails as fetch_deadline instead of sleeping through it.
        now = [1000.0]
        sleeps = []
        fetcher = HttpFetcher(interval=0.0, retries=3, max_total_seconds=10.0,
                              clock=lambda: now[0],
                              sleep=lambda sec: sleeps.append(sec))
        self.addCleanup(fetcher.close)

        def always_429(url, deadline=None):
            now[0] += 4.0                       # the attempt itself took 4 s
            raise FetchError("http_429", url, retryable=True, retry_after=60.0)

        fetcher._get_once = always_429
        with self.assertRaises(FetchError) as ctx:
            fetcher.get("https://t.me/s/some_channel")
        self.assertEqual(ctx.exception.code, "fetch_deadline")
        self.assertEqual(sleeps, [])            # never slept past the cap

    def test_empty_proxy_variable_means_none(self):
        with mock.patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}):
            self.assertNotIn("https", _environment_proxies())


class BrokenConnectionTest(FetchTestBase):
    def test_connection_the_server_closed_is_replaced_and_retried(self):
        """A keep-alive socket the other end hung up is not trusted for the next page."""
        def handler(server, request_line, connection_index, request_index):
            if connection_index == 1 and request_index == 2:
                return None                     # the server hangs up instead of answering
            return html_response(BODY)

        server = self.server(handler)
        sleeps = []
        fetcher = self.fetcher(retries=1, sleep=sleeps.append)
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            self.assertEqual(fetcher.get(server.url).status, 200)      # page 1, connection 1
            self.assertEqual(fetcher.get(server.url).body, TEXT)       # dropped, retried on 2
            self.assertEqual(fetcher.get(server.url).status, 200)      # connection 2 is kept
        self.assertEqual(server.connections, 2)
        self.assertEqual(sleeps, [])            # a dead socket of our own is retried at once

    def test_drop_on_a_fresh_connection_waits_before_retrying(self):
        def handler(server, request_line, connection_index, request_index):
            if connection_index == 1:
                return None
            return html_response(BODY)

        server = self.server(handler)
        sleeps = []
        fetcher = self.fetcher(retries=1, sleep=sleeps.append)
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            self.assertEqual(fetcher.get(server.url).body, TEXT)
        self.assertEqual(server.connections, 2)
        self.assertEqual(sleeps, [5.0])         # a connection that never answered keeps the wait

    def test_drop_without_retry_is_a_network_error(self):
        server = self.server(lambda *args: None)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with self.assertRaises(FetchError) as caught:
                self.get(server.url, retries=0)
        self.assertEqual(caught.exception.code, "network")
        self.assertTrue(caught.exception.retryable)

    def test_truncated_body_is_a_truncated_error(self):
        def handler(server, request_line, connection_index, request_index):
            return Close(short_response(BODY, len(BODY) + 500))

        server = self.server(handler)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with self.assertRaises(FetchError) as caught:
                self.get(server.url, retries=0)
        self.assertEqual(caught.exception.code, "truncated")
        self.assertTrue(caught.exception.retryable)

    def test_truncated_body_is_read_again_on_a_new_connection(self):
        def handler(server, request_line, connection_index, request_index):
            if connection_index == 1:
                return Close(short_response(BODY, len(BODY) + 500))
            return html_response(BODY)

        server = self.server(handler)
        sleeps = []
        fetcher = self.fetcher(retries=1, sleep=sleeps.append)
        self.addCleanup(fetcher.close)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            response = fetcher.get(server.url)
        self.assertEqual(response.body, TEXT)
        self.assertEqual(server.connections, 2)
        self.assertEqual(sleeps, [])            # a cut-off page is retried at once

    def test_partial_page_never_reaches_the_parser(self):
        """A body that stops early is retried, never parsed and stored half-read."""
        def handler(server, request_line, connection_index, request_index):
            return Close(short_response(BODY[:20], len(BODY)))

        server = self.server(handler)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with self.assertRaises(FetchError) as caught:
                self.get(server.url, retries=0)
        self.assertEqual(caught.exception.code, "truncated")


class ResponseRulesTest(FetchTestBase):
    def test_redirect_means_no_public_preview(self):
        def handler(server, request_line, connection_index, request_index):
            return (b"HTTP/1.1 302 Found\r\nLocation: https://t.me/chan\r\n"
                    b"Content-Length: 0\r\nConnection: keep-alive\r\n\r\n")

        server = self.server(handler)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with self.assertRaises(FetchError) as caught:
                self.get(server.url, retries=0)
        self.assertEqual(caught.exception.code, "preview_unavailable")

    def test_rate_limit_keeps_its_retry_after(self):
        def handler(server, request_line, connection_index, request_index):
            return (b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 7\r\n"
                    b"Content-Length: 0\r\nConnection: keep-alive\r\n\r\n")

        server = self.server(handler)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with self.assertRaises(FetchError) as caught:
                self.get(server.url, retries=0)
        self.assertEqual(caught.exception.code, "http_429")
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(caught.exception.retry_after, 7.0)

    def test_non_html_is_refused(self):
        def handler(server, request_line, connection_index, request_index):
            return html_response(b"%PDF-1.4", content_type="application/pdf")

        server = self.server(handler)
        with mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with self.assertRaises(FetchError) as caught:
                self.get(server.url, retries=0)
        self.assertEqual(caught.exception.code, "not_html")

    def test_oversized_page_is_refused_and_its_socket_dropped(self):
        def handler(server, request_line, connection_index, request_index):
            return html_response(b"<html>" + b"x" * 4096 + b"</html>")

        server = self.server(handler)
        with mock.patch.object(fetch_module, "MAX_HTML_BYTES", 1024), \
                mock.patch.object(fetch_module, "ALLOWED_URL", LOCAL_URL), self.environment():
            with self.assertRaises(FetchError) as caught:
                self.get(server.url, retries=0)
        self.assertEqual(caught.exception.code, "page_too_large")
        self.assertTrue(server.wait_for_closed_connections(1))


def _monotonic() -> float:
    import time
    return time.monotonic()


if __name__ == "__main__":
    unittest.main()
