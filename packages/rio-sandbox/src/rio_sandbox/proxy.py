"""A host-filtering HTTP proxy for sandboxed commands.

Commands with a ``net`` host list reach the network only through this proxy:
``CONNECT host:port`` (HTTPS, tunnelled without decryption) or a plain HTTP
request with an absolute URL. A host not on the list gets ``403``. The proxy
runs on the host, outside the sandbox, on a loopback TCP port (macOS) or a unix
socket (Linux).
"""

from __future__ import annotations

import select
import socket
import socketserver
import threading
from contextlib import suppress
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from rio_sandbox.policy import Net, host_allowed

MAX_HEAD_BYTES = 64 * 1024
CONNECT_TIMEOUT_S = 15.0
_HOP_HEADERS = ("proxy-connection", "proxy-authorization", "connection", "keep-alive")


def pump(a: socket.socket, b: socket.socket) -> None:
    """Copy bytes both ways until either side closes."""
    socks = [a, b]
    try:
        while True:
            readable, _, _ = select.select(socks, [], [], 300)
            if not readable:
                return
            for src in readable:
                data = src.recv(65536)
                if not data:
                    return
                (b if src is a else a).sendall(data)
    except OSError:
        return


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
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk or len(head) > MAX_HEAD_BYTES:
                return
            head += chunk
        raw_head, _, rest = head.partition(b"\r\n\r\n")
        lines = raw_head.decode("latin-1").split("\r\n")
        try:
            method, host, port, path = parse_target(lines[0])
        except ValueError as exc:
            self._reply("400 Bad Request", f"rio-sandbox: {exc}\n")
            return
        if not host_allowed(cast(_Server, self.server).net, host):
            self._reply("403 Forbidden", f"rio-sandbox: {host} is not in the sandbox net list\n")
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


class _Server(socketserver.ThreadingMixIn, socketserver.BaseServer):
    daemon_threads = True
    net: Net


class _TCPServer(_Server, socketserver.TCPServer):
    pass


class _UnixServer(_Server, socketserver.UnixStreamServer):
    pass


class Proxy:
    """A running proxy; ``close()`` stops it."""

    def __init__(self, net: Net, unix_path: Path | None = None) -> None:
        if unix_path is None:
            server: _Server = _TCPServer(("127.0.0.1", 0), _Handler)
        else:
            server = _UnixServer(str(unix_path), _Handler)
        server.net = net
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
