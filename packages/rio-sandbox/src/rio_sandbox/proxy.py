"""A host-filtering HTTP proxy for sandboxed commands.

Commands with a ``net`` host list reach the network only through this proxy:
``CONNECT host:port`` (HTTPS, tunnelled without decryption) or a plain HTTP
request with an absolute URL. A host not on the list gets ``403``. The proxy
runs on the host, outside the sandbox, on a loopback TCP port or a unix socket.

For a host that a secret may be sent to, the proxy ends the client's TLS with a
certificate from a per-session CA (trusted only inside the sandbox), replaces
the secret's placeholder in the request head with the real value, and opens its
own verified TLS connection to the host. Other hosts are tunnelled untouched.
"""

from __future__ import annotations

import base64
import binascii
import select
import socket
import socketserver
import ssl
import threading
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

import certifi

from rio_sandbox.ca import CA
from rio_sandbox.policy import Net, Secret, host_allowed

MAX_HEAD_BYTES = 64 * 1024
CONNECT_TIMEOUT_S = 15.0
_HOP_HEADERS = ("proxy-connection", "proxy-authorization", "connection", "keep-alive")


def pump(a: socket.socket, b: socket.socket) -> None:
    """Copy bytes both ways until either side closes."""
    socks = [a, b]
    try:
        while True:
            # TLS sockets may hold decrypted bytes that select() cannot see.
            ready = [s for s in socks if isinstance(s, ssl.SSLSocket) and s.pending()]
            if not ready:
                ready, _, _ = select.select(socks, [], [], 300)
                if not ready:
                    return
            for src in ready:
                data = src.recv(65536)
                if not data:
                    return
                (b if src is a else a).sendall(data)
    except OSError:
        return


def upstream_context() -> ssl.SSLContext:
    """Verify real hosts against Mozilla's roots, as a client outside the sandbox would."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.set_alpn_protocols(["http/1.1"])
    return ctx


def inject(head: str, values: Sequence[tuple[str, str]]) -> str:
    """Replace ``(placeholder, value)`` pairs in a request head, inside Basic auth too."""
    lines = head.split("\r\n")
    out = []
    for line in lines:
        name, sep, value = line.partition(":")
        scheme, _, token = value.strip().partition(" ")
        if sep and name.strip().lower() == "authorization" and scheme.lower() == "basic":
            with suppress(binascii.Error, UnicodeDecodeError):
                plain = base64.b64decode(token, validate=True).decode()
                for placeholder, real in values:
                    plain = plain.replace(placeholder, real)
                line = f"{name}: Basic {base64.b64encode(plain.encode()).decode()}"
        for placeholder, real in values:
            line = line.replace(placeholder, real)
        out.append(line)
    return "\r\n".join(out)


def read_head(sock: socket.socket) -> tuple[bytes, bytes] | None:
    """``(head, rest)`` of an HTTP request, or ``None`` if the peer closed first."""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk or len(data) > MAX_HEAD_BYTES:
            return None
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def _with_close(head: str) -> str:
    """One request per connection, so every request head passes through ``inject``."""
    lines = [
        h for h in head.split("\r\n") if h.split(":", 1)[0].strip().lower() not in _HOP_HEADERS
    ]
    return "\r\n".join([*lines, "Connection: close"])


def parse_target(line: str) -> tuple[str, str, int, str]:
    """``(method, host, port, origin-form path)`` from a proxy request line."""
    parts = line.split()
    if len(parts) != 3:
        raise ValueError(f"bad request line: {line!r}")
    method, target, _version = parts
    if method == "CONNECT":
        host, _, port = target.rpartition(":")
        return method, host.strip("[]"), int(port), ""
    url = urlsplit(target)
    if url.scheme != "http" or not url.hostname:
        raise ValueError(f"not an absolute http URL: {target!r}")
    path = url.path or "/"
    if url.query:
        path += "?" + url.query
    return method, url.hostname, url.port or 80, path


class _Handler(socketserver.BaseRequestHandler):
    def _reply(self, status: str, text: str) -> None:
        body = text.encode()
        head = f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        with suppress(OSError):
            self.request.sendall(head.encode() + body)

    def handle(self) -> None:
        client: socket.socket = self.request
        got = read_head(client)
        if got is None:
            return
        raw_head, rest = got
        lines = raw_head.decode("latin-1").split("\r\n")
        try:
            method, host, port, path = parse_target(lines[0])
        except ValueError as exc:
            self._reply("400 Bad Request", f"rio-sandbox: {exc}\n")
            return
        server = cast(_Server, self.server)
        if not host_allowed(server.net, host):
            self._reply("403 Forbidden", f"rio-sandbox: {host} is not in the sandbox net list\n")
            return
        values = [(s.placeholder, v) for s, v in server.secrets if s.sent_to(host)]
        if method == "CONNECT" and values and server.ca is not None:
            self._intercept(host, port, rest, values, server.ca)
            return
        try:
            upstream = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S)
        except OSError as exc:
            self._reply("502 Bad Gateway", f"rio-sandbox: cannot reach {host}:{port}: {exc}\n")
            return
        with upstream:
            upstream.settimeout(None)
            if method == "CONNECT":
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                version = lines[0].split()[2]
                headers = [
                    h for h in lines[1:] if h.split(":", 1)[0].strip().lower() not in _HOP_HEADERS
                ]
                out = [f"{method} {path} {version}", *headers, "Connection: close", "", ""]
                upstream.sendall("\r\n".join(out).encode("latin-1") + rest)
            pump(client, upstream)

    def _intercept(
        self, host: str, port: int, rest: bytes, values: list[tuple[str, str]], ca: CA
    ) -> None:
        client: socket.socket = self.request
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        if rest:
            return  # TLS from the client cannot start before our 200
        try:
            inner = ca.server_context(host).wrap_socket(client, server_side=True)
        except (OSError, ssl.SSLError):
            return  # the client does not trust the session CA
        with inner:
            got = read_head(inner)
            if got is None:
                return
            head, body = got
            try:
                raw = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S)
                upstream = upstream_context().wrap_socket(raw, server_hostname=host)
            except (OSError, ssl.SSLError) as exc:
                text = f"rio-sandbox: cannot reach {host}:{port}: {exc}\n".encode()
                with suppress(OSError):
                    inner.sendall(
                        b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n"
                        + f"Content-Length: {len(text)}\r\n\r\n".encode()
                        + text
                    )
                return
            with upstream:
                upstream.settimeout(None)
                request = inject(_with_close(head.decode("latin-1")), values)
                upstream.sendall(request.encode("latin-1") + b"\r\n\r\n" + body)
                pump(inner, upstream)


class _Server(socketserver.ThreadingMixIn, socketserver.BaseServer):
    daemon_threads = True
    net: Net
    secrets: list[tuple[Secret, str]]
    ca: CA | None


class _TCPServer(_Server, socketserver.TCPServer):
    pass


class _UnixServer(_Server, socketserver.UnixStreamServer):
    pass


class Proxy:
    """A running proxy; ``close()`` stops it."""

    def __init__(
        self, net: Net, unix_path: Path | None = None, secrets: Sequence[Secret] = ()
    ) -> None:
        resolved = [(secret, secret.resolve()) for secret in secrets]
        self.ca = CA() if resolved else None
        if unix_path is None:
            server: _Server = _TCPServer(("127.0.0.1", 0), _Handler)
        else:
            server = _UnixServer(str(unix_path), _Handler)
        server.net = net
        server.secrets = resolved
        server.ca = self.ca
        self._server = server
        self.unix_path = unix_path
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        """The loopback TCP port (TCP proxies only)."""
        return int(self._server.socket.getsockname()[1])

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        if self.unix_path is not None:
            self.unix_path.unlink(missing_ok=True)
