"""Plan 9 ``ip(3)`` / ``ndb(8)`` networking behind ``/net/`` for Small Python's ``open()``.

Exposes file-based TCP, UDP, and TLS connections plus connection-server (``cs``)
and DNS (``dns``) resolution:

- ``/net/`` — index of protocols (``tcp/``, ``udp/``, ``tls/``) and ``cs`` / ``dns``
- ``/net/cs`` (``r+``) — translate Plan 9 dial string ``[proto!]host!port``
- ``/net/dns`` (``r+``) — resolve hostname to IP addresses
- ``/net/<proto>/clone`` (``r`` / ``r+``) — allocate a connection id (optionally
  running a control message such as ``connect host!port`` or ``announce 127.0.0.1!0``)
- ``/net/<proto>/<id>/{ctl,data,listen,local,remote,status}`` — control, exchange
  data, accept connections, and inspect endpoints

Network access is bounded by connection/byte/timeout limits and user-owned
``~/.rio/config.json`` ``net_policy`` (never loaded from a repository). Cloud
metadata link-local addresses are blocked by default.
"""

from __future__ import annotations

import codecs
import fnmatch
import ipaddress
import select
import socket
import ssl
import threading
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, get_args

from rio._util import load_user_config

NetProto = Literal["tcp", "udp", "tls"]
NetState = Literal["Closed", "Allocated", "Announced", "Established"]

NET_PROTOS: tuple[NetProto, ...] = get_args(NetProto)
MAX_NET_CONNS = 64
MAX_NET_READ_BYTES = 1024 * 1024  # 1 MiB
MAX_NET_WRITE_BYTES = 1024 * 1024  # 1 MiB
DEFAULT_NET_TIMEOUT_S = 15.0
MIN_NET_TIMEOUT_S = 0.1
MAX_NET_TIMEOUT_S = 60.0
# fd00:ec2::254 is AWS IMDS over IPv6 (unique-local, so not caught by is_link_local).
_METADATA_HOSTS = frozenset({"169.254.169.254", "fd00:ec2::254", "metadata.google.internal"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass
class NetPolicy:
    """User-owned networking policy for ``/net/``."""

    enabled: bool = True
    allow_hosts: list[str] = field(default_factory=list)
    deny_hosts: list[str] = field(default_factory=list)
    allow_metadata: bool = False
    allow_non_loopback_bind: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.enabled, bool):
            raise ValueError("net_policy.enabled must be a boolean")
        if not isinstance(self.allow_metadata, bool):
            raise ValueError("net_policy.allow_metadata must be a boolean")
        if not isinstance(self.allow_non_loopback_bind, bool):
            raise ValueError("net_policy.allow_non_loopback_bind must be a boolean")
        if not isinstance(self.allow_hosts, list) or not all(
            isinstance(h, str) for h in self.allow_hosts
        ):
            raise ValueError("net_policy.allow_hosts must be a list of strings")
        if not isinstance(self.deny_hosts, list) or not all(
            isinstance(h, str) for h in self.deny_hosts
        ):
            raise ValueError("net_policy.deny_hosts must be a list of strings")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> NetPolicy:
        allow_hosts = data.get("allow_hosts", [])
        deny_hosts = data.get("deny_hosts", [])
        return cls(
            enabled=data.get("enabled", True),
            allow_hosts=list(allow_hosts) if isinstance(allow_hosts, list) else allow_hosts,
            deny_hosts=list(deny_hosts) if isinstance(deny_hosts, list) else deny_hosts,
            allow_metadata=data.get("allow_metadata", False),
            allow_non_loopback_bind=data.get("allow_non_loopback_bind", False),
        )


@dataclass
class NetConnInfo:
    """Snapshot of one Plan 9 ``/net/<proto>/<id>`` connection."""

    proto: NetProto
    conn_id: str
    state: NetState = "Allocated"
    local: str = ""
    remote: str = ""
    timeout_s: float = DEFAULT_NET_TIMEOUT_S


def load_net_policy(home: Path | None = None) -> NetPolicy:
    """Read optional ``net_policy`` from ``~/.rio/config.json``; never from a repo."""
    section = load_user_config(home).get("net_policy")
    return NetPolicy.from_dict(section) if isinstance(section, dict) else NetPolicy()


def _is_metadata_target(host: str) -> bool:
    low = host.strip().lower().rstrip(".")
    if low in _METADATA_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(low)
    except ValueError:
        return False
    return addr.is_link_local or str(addr) in _METADATA_HOSTS


def _is_loopback_host(host: str) -> bool:
    low = host.strip().lower()
    if low in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(low).is_loopback
    except ValueError:
        return False


def parse_proto(raw: str) -> NetProto | None:
    """Return a typed :data:`NetProto` if ``raw`` is a supported protocol, else ``None``."""
    low = raw.strip().lower()
    if low == "tcp":
        return "tcp"
    if low == "udp":
        return "udp"
    if low == "tls":
        return "tls"
    return None


def check_net_policy(host: str, resolved_ips: list[str], policy: NetPolicy) -> None:
    """Enforce ``policy`` on ``host`` and every resolved IP address."""
    if not policy.enabled:
        raise PermissionError("Network access is disabled by net_policy")
    candidates = [host.strip().lower().rstrip("."), *(ip.lower() for ip in resolved_ips)]
    if not policy.allow_metadata:
        for item in candidates:
            if _is_metadata_target(item):
                raise PermissionError(f"Blocked metadata/link-local target: {item}")
    deny_pats = [p.lower() for p in policy.deny_hosts]
    for item in candidates:
        if any(fnmatch.fnmatchcase(item, pat) for pat in deny_pats):
            raise PermissionError(f"Blocked by net_policy deny_hosts: {item}")
    if policy.allow_hosts:
        allow_pats = [p.lower() for p in policy.allow_hosts]
        if not any(fnmatch.fnmatchcase(item, pat) for item in candidates for pat in allow_pats):
            raise PermissionError(f"Host not in net_policy allow_hosts: {host}")


def parse_addr(raw: str, *, allow_zero_port: bool = False) -> tuple[str, int]:
    """Parse a Plan 9 ``host!port`` or standard ``host:port`` network address."""
    text = raw.strip()
    if not text or any(ch in text for ch in ("\x00", "\r", "\n")):
        raise ValueError(f"Invalid network address: {raw!r}")
    if "!" in text:
        host, _, port_str = text.rpartition("!")
    elif text.startswith("[") and "]:" in text:
        host, _, port_str = text.rpartition(":")
    elif text.count(":") == 1:
        host, _, port_str = text.partition(":")
    else:
        raise ValueError(f"Address must be 'host!port' or 'host:port': {raw!r}")
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise ValueError(f"Missing host in address: {raw!r}")
    if not port_str.isascii() or not port_str.isdigit():
        raise ValueError(f"Invalid port in address: {raw!r}")
    port = int(port_str)
    min_port = 0 if allow_zero_port else 1
    if not (min_port <= port <= 65535):
        raise ValueError(f"Port must be from {min_port} to 65535: {port}")
    return host, port


def _fmt_sockaddr(addr: tuple[object, ...] | None) -> str:
    if not addr or len(addr) < 2:
        return ""
    host, port = str(addr[0]), int(str(addr[1]))
    return f"{host}!{port}"


def _bounded(timeout_s: float, max_wait_s: float | None) -> float:
    return timeout_s if max_wait_s is None else max(0.001, min(timeout_s, max_wait_s))


class _NetConn:
    def __init__(self, proto: NetProto, conn_id: str) -> None:
        self.info = NetConnInfo(proto=proto, conn_id=conn_id)
        self.sock: socket.socket | None = None
        # Streams keep a decoder so a UTF-8 character split across reads is not mangled.
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def close_sock(self) -> None:
        if self.sock is not None:
            with suppress(OSError):
                self.sock.close()
            self.sock = None
        self.info.state = "Closed"


class NetManager:
    """Thread-safe lifecycle manager for Plan 9 ``/net/`` connections."""

    def __init__(self, policy: NetPolicy | None = None) -> None:
        self.policy = policy if policy is not None else load_net_policy()
        self._lock = threading.Lock()
        self._next_id: dict[NetProto, int] = {p: 0 for p in NET_PROTOS}
        self._conns: dict[NetProto, dict[str, _NetConn]] = {p: {} for p in NET_PROTOS}
        self._closed = False

    def _active_count_locked(self) -> int:
        return sum(
            1
            for bucket in self._conns.values()
            for conn in bucket.values()
            if conn.info.state != "Closed"
        )

    def _get(self, proto: NetProto, conn_id: str) -> _NetConn:
        with self._lock:
            conn = self._conns[proto].get(conn_id)
            if conn is None:
                raise FileNotFoundError(f"Unknown net connection: /net/{proto}/{conn_id}")
            return conn

    def _resolve(
        self, host: str, port: int, socktype: int
    ) -> Sequence[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[Any, ...]]]:
        check_net_policy(host, [], self.policy)
        try:
            infos = socket.getaddrinfo(host, port, type=socktype)
        except OSError as exc:
            raise OSError(f"Cannot resolve {host!r}: {exc}") from None
        ips = [str(item[4][0]) for item in infos]
        check_net_policy(host, ips, self.policy)
        return infos

    def cs(self, query: str) -> str:
        """Plan 9 connection server: translate ``[proto!]host!port`` to clone + ip!port."""
        text = query.strip()
        if not text:
            raise ValueError("cs query must be '[proto!]host!port'")
        parts = text.split("!")
        proto: NetProto = "tcp"
        if len(parts) == 3:
            parsed_proto = parse_proto(parts[0])
            if parsed_proto is None:
                raise ValueError(f"Unsupported protocol {parts[0]!r}; expected {NET_PROTOS}")
            proto = parsed_proto
            addr_raw = f"{parts[1]}!{parts[2]}"
        elif len(parts) == 2:
            addr_raw = text
        else:
            raise ValueError("cs query must be '[proto!]host!port'")
        host, port = parse_addr(addr_raw)
        socktype = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
        infos = self._resolve(host, port, socktype)
        seen: list[str] = []
        for item in infos:
            ip = str(item[4][0])
            line = f"/net/{proto}/clone {ip}!{port}"
            if line not in seen:
                seen.append(line)
        return "\n".join(seen) + ("\n" if seen else "")

    def dns(self, query: str) -> str:
        """Plan 9 DNS lookup: ``<host> [ip|a|aaaa]`` -> ``<host> ip <addr>``."""
        tokens = query.strip().split()
        if not tokens:
            raise ValueError("dns query must be '<hostname> [ip|a|aaaa]'")
        host = tokens[0]
        qtype = tokens[1].lower() if len(tokens) > 1 else "ip"
        if qtype not in ("ip", "a", "aaaa"):
            raise ValueError(f"Unsupported dns record type {qtype!r}; expected ip, a, or aaaa")
        family = (
            socket.AF_INET
            if qtype == "a"
            else socket.AF_INET6
            if qtype == "aaaa"
            else socket.AF_UNSPEC
        )
        check_net_policy(host, [], self.policy)
        try:
            infos = socket.getaddrinfo(host, None, family=family, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise OSError(f"DNS lookup failed for {host!r}: {exc}") from None
        ips: list[str] = []
        for item in infos:
            ip = str(item[4][0])
            if ip not in ips:
                ips.append(ip)
        check_net_policy(host, ips, self.policy)
        return "".join(f"{host} ip {ip}\n" for ip in ips)

    def list_proto(self, proto: NetProto) -> list[NetConnInfo]:
        with self._lock:
            return [
                replace(conn.info)
                for _, conn in sorted(self._conns[proto].items(), key=lambda kv: int(kv[0]))
            ]

    def clone(self, proto: NetProto, initial_ctl: str | None = None) -> str:
        """Allocate a new connection slot under ``/net/<proto>/<id>``."""
        if not self.policy.enabled:
            raise PermissionError("Network access is disabled by net_policy")
        with self._lock:
            if self._closed:
                raise OSError("Network manager is closed")
            if self._active_count_locked() >= MAX_NET_CONNS:
                raise OSError(f"Connection limit ({MAX_NET_CONNS}) reached")
            cid = str(self._next_id[proto])
            self._next_id[proto] += 1
            conn = _NetConn(proto, cid)
            self._conns[proto][cid] = conn
        if initial_ctl is not None and initial_ctl.strip():
            try:
                self.ctl(proto, cid, initial_ctl)
            except Exception:
                with self._lock:
                    conn.close_sock()
                raise
        return f"{cid}\n"

    def status(self, proto: NetProto, conn_id: str) -> str:
        conn = self._get(proto, conn_id)
        with self._lock:
            info = replace(conn.info)
        parts: list[str] = [info.state]
        if info.local:
            parts.append(info.local)
        if info.remote:
            parts.append(info.remote)
        return " ".join(parts) + "\n"

    def local(self, proto: NetProto, conn_id: str) -> str:
        conn = self._get(proto, conn_id)
        with self._lock:
            return (conn.info.local + "\n") if conn.info.local else ""

    def remote(self, proto: NetProto, conn_id: str) -> str:
        conn = self._get(proto, conn_id)
        with self._lock:
            return (conn.info.remote + "\n") if conn.info.remote else ""

    def ctl(self, proto: NetProto, conn_id: str, command: str) -> str:
        """Execute Plan 9 ``ip(3)`` control command(s) on ``/net/<proto>/<id>/ctl``."""
        lines = [line.strip() for line in command.splitlines() if line.strip()]
        if not lines:
            raise ValueError("ctl command must not be empty")
        conn = self._get(proto, conn_id)
        for line in lines:
            tokens = line.split(None, 1)
            verb = tokens[0].lower()
            arg = tokens[1].strip() if len(tokens) > 1 else ""
            if verb in ("hangup", "close"):
                with self._lock:
                    conn.close_sock()
            elif verb == "timeout":
                try:
                    t_s = float(arg)
                except ValueError:
                    raise ValueError(f"Invalid timeout value: {arg!r}") from None
                if not (MIN_NET_TIMEOUT_S <= t_s <= MAX_NET_TIMEOUT_S):
                    raise ValueError(
                        f"timeout must be from {MIN_NET_TIMEOUT_S} to {MAX_NET_TIMEOUT_S} seconds"
                    )
                with self._lock:
                    conn.info.timeout_s = t_s
                    if conn.sock is not None:
                        conn.sock.settimeout(t_s)
            elif verb == "connect":
                self._ctl_connect(proto, conn, arg)
            elif verb == "announce":
                self._ctl_announce(proto, conn, arg)
            else:
                raise ValueError(
                    f"Unknown net ctl command {verb!r}; expected connect, announce, "
                    "timeout, hangup, or close"
                )
        return self.status(proto, conn_id)

    def _ctl_connect(self, proto: NetProto, conn: _NetConn, addr_raw: str) -> None:
        host, port = parse_addr(addr_raw, allow_zero_port=False)
        socktype = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
        infos = self._resolve(host, port, socktype)
        with self._lock:
            if conn.info.state != "Allocated":
                raise OSError(f"Connection is {conn.info.state}; allocate via clone first")
            timeout_s = conn.info.timeout_s
        last_err: OSError | None = None
        connected: socket.socket | None = None
        for family, kind, ipproto, _, sockaddr in infos:
            raw_sock = socket.socket(family, kind, ipproto)
            raw_sock.settimeout(timeout_s)
            try:
                raw_sock.connect(sockaddr)
                if proto == "tls":
                    ctx = ssl.create_default_context()
                    connected = ctx.wrap_socket(raw_sock, server_hostname=host)
                else:
                    connected = raw_sock
                break
            except OSError as exc:
                raw_sock.close()
                last_err = exc
        if connected is None:
            raise OSError(f"connect {addr_raw} failed: {last_err}") from None
        with self._lock:
            state: NetState = conn.info.state
            if self._closed or state == "Closed":
                connected.close()
                raise OSError("Connection was closed")
            conn.sock = connected
            conn.info.state = "Established"
            conn.info.local = _fmt_sockaddr(connected.getsockname())
            conn.info.remote = _fmt_sockaddr(connected.getpeername())

    def _ctl_announce(self, proto: NetProto, conn: _NetConn, addr_raw: str) -> None:
        if proto == "tls":
            raise ValueError("announce is supported only for tcp and udp")
        host, port = parse_addr(addr_raw, allow_zero_port=True)
        if host == "*":
            host = "127.0.0.1"
        if not self.policy.allow_non_loopback_bind and not _is_loopback_host(host):
            raise PermissionError(
                f"Refusing to announce on non-loopback address {host!r} "
                "(enable net_policy.allow_non_loopback_bind in ~/.rio/config.json)"
            )
        socktype = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
        infos = self._resolve(host, port, socktype)
        family, kind, ipproto, _, sockaddr = infos[0]
        with self._lock:
            if conn.info.state != "Allocated":
                raise OSError(f"Connection is {conn.info.state}; allocate via clone first")
            timeout_s = conn.info.timeout_s
        bound = socket.socket(family, kind, ipproto)
        bound.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        bound.settimeout(timeout_s)
        try:
            bound.bind(sockaddr)
            if proto == "tcp":
                bound.listen(16)
        except OSError:
            bound.close()
            raise
        with self._lock:
            state: NetState = conn.info.state
            if self._closed or state == "Closed":
                bound.close()
                raise OSError("Connection was closed")
            conn.sock = bound
            conn.info.state = "Announced"
            conn.info.local = _fmt_sockaddr(bound.getsockname())

    def listen(self, proto: NetProto, conn_id: str, max_wait_s: float | None = None) -> str:
        """Plan 9 ``/net/tcp/<id>/listen``: accept one incoming connection and return its id."""
        if proto != "tcp":
            raise PermissionError(f"listen is only supported on tcp connections (got {proto})")
        conn = self._get(proto, conn_id)
        with self._lock:
            if conn.info.state != "Announced" or conn.sock is None:
                raise OSError(f"Connection {conn_id} is not announced for listening")
            listener = conn.sock
            timeout_s = conn.info.timeout_s
        listener.settimeout(_bounded(timeout_s, max_wait_s))
        accepted, peer = listener.accept()
        with self._lock:
            if self._closed or self._active_count_locked() >= MAX_NET_CONNS:
                accepted.close()
                raise OSError("Cannot accept connection (closed or connection limit reached)")
            new_id = str(self._next_id[proto])
            self._next_id[proto] += 1
            child = _NetConn(proto, new_id)
            accepted.settimeout(timeout_s)
            child.sock = accepted
            child.info.state = "Established"
            child.info.timeout_s = timeout_s
            child.info.local = _fmt_sockaddr(accepted.getsockname())
            child.info.remote = _fmt_sockaddr(peer)
            self._conns[proto][new_id] = child
        return f"{new_id}\n"

    def write_data(self, proto: NetProto, conn_id: str, payload: str) -> str:
        """Send UTF-8 bytes on an established connection; returns byte count sent."""
        raw = payload.encode("utf-8")
        if len(raw) > MAX_NET_WRITE_BYTES:
            raise ValueError(f"Write exceeds {MAX_NET_WRITE_BYTES} bytes")
        conn = self._get(proto, conn_id)
        with self._lock:
            sock = conn.sock
            state = conn.info.state
            timeout_s = conn.info.timeout_s
        if sock is None or state != "Established":
            raise OSError(f"Connection {conn_id} is not established (state: {state})")
        sock.settimeout(timeout_s)
        if proto == "udp":
            sent = sock.send(raw)
        else:
            sock.sendall(raw)
            sent = len(raw)
        return f"{sent}\n"

    def read_data(self, proto: NetProto, conn_id: str, max_wait_s: float | None = None) -> str:
        """Read available UTF-8 bytes (up to 1 MiB) from a connected or bound socket."""
        conn = self._get(proto, conn_id)
        with self._lock:
            sock = conn.sock
            state = conn.info.state
            timeout_s = conn.info.timeout_s
        if sock is None or state not in ("Established", "Announced"):
            raise OSError(f"Connection {conn_id} is not open for data (state: {state})")
        wait_s = _bounded(timeout_s, max_wait_s)
        if proto == "udp":
            sock.settimeout(wait_s)
            data, peer = sock.recvfrom(min(65536, MAX_NET_READ_BYTES))
            if state == "Announced" and peer:
                with self._lock:
                    conn.info.remote = _fmt_sockaddr(peer)
            return data.decode("utf-8", errors="replace")
        if state != "Established":
            raise OSError(f"TCP/TLS connection {conn_id} is not established (state: {state})")
        sock.settimeout(wait_s)
        first = sock.recv(min(65536, MAX_NET_READ_BYTES))
        if not first:
            return conn.decoder.decode(b"", final=True)
        chunks = [first]
        total = len(first)
        while total < MAX_NET_READ_BYTES:
            has_pending = isinstance(sock, ssl.SSLSocket) and sock.pending() > 0
            if not has_pending and not select.select([sock], [], [], 0.02)[0]:
                break
            sock.settimeout(0.05)
            try:
                more = sock.recv(min(65536, MAX_NET_READ_BYTES - total))
            except TimeoutError:
                break
            if not more:
                break
            chunks.append(more)
            total += len(more)
        sock.settimeout(timeout_s)
        return conn.decoder.decode(b"".join(chunks))

    def close(self) -> None:
        """Close all open sockets and reject new allocations."""
        with self._lock:
            self._closed = True
            for bucket in self._conns.values():
                for conn in bucket.values():
                    conn.close_sock()
