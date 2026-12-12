"""Loopback stand-ins for t.me and for an HTTPS proxy, for the fetch tests.

`TinyServer` speaks just enough HTTP/1.1 to answer the fetcher on a real socket:
it keeps a connection open between requests, and the test decides what each
request gets back (a page, a short body, or no answer at all). `ConnectProxy` is
a CONNECT tunnel that records what the fetcher asked it to reach. Both listen on
127.0.0.1 with a port the OS picks, so the tests need no network and no fixed
port.
"""

from __future__ import annotations

import select
import socket
import ssl
import subprocess
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# a certificate the test client is told to trust
# ---------------------------------------------------------------------------

def generate_certificate(directory: str) -> Tuple[str, str]:
    """A self-signed certificate for 127.0.0.1, written into `directory`.

    Needs the `openssl` command; the caller skips its TLS tests when that fails.
    """
    import os

    cert = os.path.join(directory, "cert.pem")
    key = os.path.join(directory, "key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", key, "-out", cert, "-days", "3",
         "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1",
         "-addext", "basicConstraints=critical,CA:TRUE"],
        check=True, capture_output=True, timeout=60,
    )
    return cert, key


# ---------------------------------------------------------------------------
# responses
# ---------------------------------------------------------------------------

def html_response(body: bytes, status: str = "200 OK",
                  content_type: str = "text/html; charset=utf-8",
                  extra_headers: str = "") -> bytes:
    return (f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: keep-alive\r\n"
            f"{extra_headers}\r\n").encode("latin-1") + body


class Close:
    """A response the server sends and then ends the connection with.

    Returning one from a handler is how a test makes the other end hang up mid-page
    (a proxy timing out) instead of waiting for the next request.
    """

    def __init__(self, payload: bytes):
        self.payload = payload


def short_response(body: bytes, declared_length: int) -> bytes:
    """Headers promising `declared_length`, then fewer bytes and a closed socket."""
    return (f"HTTP/1.1 200 OK\r\n"
            f"Content-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {declared_length}\r\n"
            f"Connection: keep-alive\r\n\r\n").encode("latin-1") + body


Handler = Callable[["TinyServer", str, int, int], Optional[bytes]]


# ---------------------------------------------------------------------------
# HTTPS server
# ---------------------------------------------------------------------------

class TinyServer:
    """A loopback HTTPS server whose answers the test writes.

    `handler(server, request_line, connection_index, request_index)` returns the
    raw response bytes, or None to close the connection without answering (the
    way a server drops a keep-alive socket it no longer wants). Connection and
    request numbers start at 1.
    """

    def __init__(self, certfile: str, keyfile: str, handler: Handler):
        self.handler = handler
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(certfile, keyfile)
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(16)
        self.port = self.socket.getsockname()[1]
        self.connections = 0            # accepted TCP connections
        self.requests: List[Tuple[int, int, str, Dict[str, str]]] = []
        self.finished = 0               # connections whose socket is closed
        self._lock = threading.Lock()
        self._closed = False
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"https://127.0.0.1:{self.port}/s/chan"

    def close(self) -> None:
        self._closed = True
        try:
            self.socket.close()
        except OSError:
            pass

    def wait_for_closed_connections(self, count: int = 1, timeout: float = 5.0) -> bool:
        """Wait until `count` connections have ended, so a test can check a close."""
        deadline = _now() + timeout
        while _now() < deadline:
            with self._lock:
                if self.finished >= count:
                    return True
            _sleep(0.01)
        return False

    # -- internals ---------------------------------------------------------

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                raw, _ = self.socket.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
                index = self.connections
            threading.Thread(target=self._serve, args=(raw, index), daemon=True).start()

    def _serve(self, raw: socket.socket, connection_index: int) -> None:
        try:
            conn = self.context.wrap_socket(raw, server_side=True)
        except (OSError, ssl.SSLError):
            _close(raw)
            return
        try:
            request_index = 0
            while True:
                head = _read_head(conn)
                if head is None:
                    return
                request_line, headers = _parse_head(head)
                request_index += 1
                with self._lock:
                    self.requests.append((connection_index, request_index, request_line, headers))
                response = self.handler(self, request_line, connection_index, request_index)
                if response is None:
                    return
                if isinstance(response, Close):
                    conn.sendall(response.payload)
                    return
                conn.sendall(response)
        except (OSError, ssl.SSLError):
            pass
        finally:
            _close(conn)
            with self._lock:
                self.finished += 1


# ---------------------------------------------------------------------------
# CONNECT proxy
# ---------------------------------------------------------------------------

class ConnectProxy:
    """A minimal HTTPS proxy: answers CONNECT and pipes both ways.

    `tunnels` records `(target, headers)` for every CONNECT it was asked for.
    """

    def __init__(self):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.socket.bind(("127.0.0.1", 0))
        self.socket.listen(16)
        self.port = self.socket.getsockname()[1]
        self.tunnels: List[Tuple[str, Dict[str, str]]] = []
        self._lock = threading.Lock()
        self._closed = False
        threading.Thread(target=self._accept_loop, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._closed = True
        try:
            self.socket.close()
        except OSError:
            pass

    def _accept_loop(self) -> None:
        while not self._closed:
            try:
                client, _ = self.socket.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        upstream = None
        try:
            head = _read_head(client)
            if head is None:
                return
            request_line, headers = _parse_head(head)
            parts = request_line.split()
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n\r\n")
                return
            target = parts[1]
            with self._lock:
                self.tunnels.append((target, headers))
            host, _, port = target.rpartition(":")
            upstream = socket.create_connection((host or target, int(port or 443)), timeout=10)
            client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            _pump(client, upstream)
        except (OSError, ValueError):
            pass
        finally:
            _close(client)
            if upstream is not None:
                _close(upstream)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def _read_head(sock) -> Optional[bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            return None
        data += chunk
        if len(data) > 65536:
            return None
    return data.split(b"\r\n\r\n", 1)[0]


def _parse_head(head: bytes) -> Tuple[str, Dict[str, str]]:
    lines = head.decode("latin-1").split("\r\n")
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name:
            headers[name.strip().lower()] = value.strip()
    return lines[0], headers


def _pump(left: socket.socket, right: socket.socket) -> None:
    sockets = [left, right]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], 10)
            if not readable:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                (right if source is left else left).sendall(data)
    except OSError:
        return


def _close(sock) -> None:
    try:
        sock.close()
    except OSError:
        pass


def _now() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)
