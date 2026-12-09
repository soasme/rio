"""Serve the OAFS tree (``RioVfs``) over 9P2000 on a private Unix domain socket.

Directory rule: a node is a directory if it is ``/``, a top-level namespace, or its
parent's listing names it with a trailing ``/``. Listings are the VFS text read at
``<dir>/``: one entry per line, the first tab/space token is the name; help lines
(``word:``), notes (``(...)``), and nested keys (``a/b``) are skipped. Session jobs
and processes (``/cmd/<n>``, ``/proc/<n>``) count as directories; ``/net`` and
``/cmd/<n>`` have fixed children because their VFS text is a summary, not a listing.

A fid mirrors codemode's ``open()``: writes buffer; the first read after writes (or on
a fid opened for writing) dispatches ``exec_write`` once; a plain read dispatches
``read`` once; later reads slice the cached bytes. Clunk flushes a pending write.
"""

from __future__ import annotations

import getpass
import hashlib
import os
import socket
import stat
import struct
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from rio._util import CallScope
from rio.vfs import RioVfs

VERSION = "9P2000"
MAX_MSIZE = 64 * 1024
IOHDRSZ = 24
MAX_WELEM = 16
MAX_WRITE_BYTES = 1 << 20
DEADLINE_S = 60.0
QTDIR = 0x80
DMDIR = 0x80000000
OREAD, OWRITE, ORDWR = 0, 1, 2

NAMESPACES = ("fs", "dev", "env", "cmd", "proc", "net", "srv", "mnt", "doc")
NET_CHILDREN = ("cs", "dns", "tcp/", "udp/", "tls/")
JOB_CHILDREN = ("status", "output", "wait", "ctl")

(Tversion, Tauth, Tattach, Tflush, Twalk, Topen, Tcreate) = (100, 102, 104, 108, 110, 112, 114)
(Tread, Twrite, Tclunk, Tremove, Tstat, Twstat) = (116, 118, 120, 122, 124, 126)
Rerror = 107


class NinepError(Exception):
    """A 9P protocol error sent back to the client as ``Rerror``."""


def error_string(exc: BaseException) -> str:
    """Map a Python exception to a 9P ``Rerror`` string."""
    if isinstance(exc, FileNotFoundError):
        return "file does not exist"
    if isinstance(exc, PermissionError):
        return "permission denied"
    return str(exc) or type(exc).__name__


def pack_str(text: str) -> bytes:
    data = text.encode("utf-8")
    return struct.pack("<H", len(data)) + data


def qid(parts: tuple[str, ...], is_dir: bool) -> bytes:
    """13-byte qid with a path stable for the path string across restarts."""
    digest = hashlib.blake2b("/".join(parts).encode("utf-8"), digest_size=8).digest()
    return struct.pack("<BI", QTDIR if is_dir else 0, 0) + digest


def pack_stat(parts: tuple[str, ...], is_dir: bool, user: str, mtime: int) -> bytes:
    """Pack one 9P2000 stat entry (permission bits are advisory; the VFS enforces access)."""
    mode = (DMDIR | 0o777) if is_dir else 0o666
    name = parts[-1] if parts else "/"
    body = (
        struct.pack("<HI", 0, 0)
        + qid(parts, is_dir)
        + struct.pack("<IIIQ", mode, mtime, mtime, 0)
        + pack_str(name)
        + pack_str(user) * 3
    )
    return struct.pack("<H", len(body)) + body


def parse_listing(text: str) -> list[str]:
    """Child names from VFS listing text; directories end with ``/``."""
    names: list[str] = []
    for line in text.splitlines():
        tokens = line.split(maxsplit=1)
        if not tokens:
            continue
        tok = tokens[0]
        if tok.startswith("(") or tok.endswith(":") or any(c in tok for c in "\"'=|"):
            continue
        if tok.startswith("/"):
            tok = tok.rstrip("/").rsplit("/", 1)[-1] + ("/" if tok.endswith("/") else "")
        elif "/" in tok.rstrip("/"):
            continue
        if tok.strip("/") and tok not in names:
            names.append(tok)
    return names


@dataclass
class Fid:
    """Per-fid state: the walked path and, once opened, its open-file buffers."""

    parts: tuple[str, ...]
    is_dir: bool
    mode: int | None = None
    buf: list[bytes] = field(default_factory=list)
    data: bytes | None = None

    @property
    def path(self) -> str:
        return "/" + "/".join(self.parts)

    @property
    def writable(self) -> bool:
        return self.mode is not None and self.mode & 3 in (OWRITE, ORDWR)


class Session:
    """One 9P connection: fid table and message dispatch."""

    def __init__(self, vfs: RioVfs, deadline_s: float = DEADLINE_S) -> None:
        self.vfs = vfs
        self.deadline_s = deadline_s
        self.msize = MAX_MSIZE
        self.fids: dict[int, Fid] = {}
        self.user = getpass.getuser()
        self.started = int(time.time())

    def scope(self) -> CallScope:
        return CallScope(time.monotonic() + self.deadline_s)

    # --- tree model -------------------------------------------------------------

    def children(self, parts: tuple[str, ...]) -> list[str]:
        """Child names of a directory; directories end with ``/``."""
        if not parts:
            return [f"{ns}/" for ns in NAMESPACES]
        if parts == ("net",):
            return list(NET_CHILDREN)
        if parts[0] == "cmd" and len(parts) == 2:
            return list(JOB_CHILDREN)
        names = parse_listing(self.vfs.read("/" + "/".join(parts) + "/", self.scope()))
        if parts in (("cmd",), ("proc",)):
            names = [f"{n}/" if n.isdigit() else n for n in names]
        if parts == ("cmd",):
            names.insert(0, "new")
        return names

    def is_dir(self, parts: tuple[str, ...]) -> bool:
        if len(parts) <= 1:
            return not parts or parts[0] in NAMESPACES
        try:
            return parts[-1] + "/" in self.children(parts[:-1])
        except Exception:
            return False  # walk is lazy: errors surface at open/read

    def dir_bytes(self, parts: tuple[str, ...]) -> bytes:
        return b"".join(
            pack_stat((*parts, n.rstrip("/")), n.endswith("/"), self.user, self.started)
            for n in self.children(parts)
        )

    # --- dispatch ---------------------------------------------------------------

    def handle(self, kind: int, body: bytes) -> tuple[int, bytes]:
        """Answer one T-message body; returns the R-type and its body."""
        try:
            handler = HANDLERS.get(kind)
            if handler is None:
                raise NinepError("operation not supported")
            return kind + 1, handler(self, body)
        except Exception as exc:
            return Rerror, pack_str(error_string(exc))

    def fid(self, num: int) -> Fid:
        found = self.fids.get(num)
        if found is None:
            raise NinepError("unknown fid")
        return found

    def t_version(self, body: bytes) -> bytes:
        msize, vlen = struct.unpack_from("<IH", body)
        version = body[6 : 6 + vlen].decode("utf-8", "replace")
        self.fids.clear()
        self.msize = max(256, min(msize, MAX_MSIZE))
        reply = VERSION if version.startswith(VERSION) else "unknown"
        return struct.pack("<I", self.msize) + pack_str(reply)

    def t_auth(self, body: bytes) -> bytes:
        raise NinepError("authentication not required")

    def t_attach(self, body: bytes) -> bytes:
        (num,) = struct.unpack_from("<I", body)
        if num in self.fids:
            raise NinepError("fid already in use")
        self.fids[num] = Fid((), True)
        return qid((), True)

    def t_flush(self, body: bytes) -> bytes:
        return b""  # requests run one at a time, so the flushed one has already replied

    def t_walk(self, body: bytes) -> bytes:
        num, newnum, count = struct.unpack_from("<IIH", body)
        start = self.fid(num)
        if start.mode is not None:
            raise NinepError("cannot walk an open fid")
        if newnum != num and newnum in self.fids:
            raise NinepError("fid already in use")
        if count > MAX_WELEM:
            raise NinepError("too many names in walk")
        names: list[str] = []
        pos = 10
        for _ in range(count):
            (size,) = struct.unpack_from("<H", body, pos)
            names.append(body[pos + 2 : pos + 2 + size].decode("utf-8"))
            pos += 2 + size
        parts, is_dir = start.parts, start.is_dir
        qids: list[bytes] = []
        for name in names:
            if name in ("", ".", "..") or "/" in name or "\x00" in name:
                if not qids:
                    raise PermissionError(f"Path traversal not allowed in OAFS: {name!r}")
                break
            parts = (*parts, name)
            is_dir = self.is_dir(parts)
            qids.append(qid(parts, is_dir))
        if len(qids) == count:
            self.fids[newnum] = Fid(parts, is_dir)
        return struct.pack("<H", len(qids)) + b"".join(qids)

    def t_open(self, body: bytes) -> bytes:
        num, mode = struct.unpack_from("<IB", body)
        target = self.fid(num)
        if target.mode is not None:
            raise NinepError("fid already open")
        target.mode = mode
        return qid(target.parts, target.is_dir) + struct.pack("<I", self.msize - IOHDRSZ)

    def t_create(self, body: bytes) -> bytes:
        raise PermissionError("create")

    def t_read(self, body: bytes) -> bytes:
        num, offset, count = struct.unpack_from("<IQI", body)
        target = self.fid(num)
        if target.mode is None:
            raise NinepError("file not open")
        count = min(count, self.msize - IOHDRSZ)
        if target.data is None:
            if target.buf or target.writable:
                payload = b"".join(target.buf).decode("utf-8")
                target.buf.clear()
                text = self.vfs.exec_write(target.path, payload, self.scope())
                target.data = text.encode("utf-8")
            elif target.is_dir:
                target.data = self.dir_bytes(target.parts)
            else:
                target.data = self.vfs.read(target.path, self.scope()).encode("utf-8")
        data = target.data
        if target.is_dir and not target.writable:
            end = offset  # only whole stat entries
            while end + 2 <= len(data):
                (size,) = struct.unpack_from("<H", data, end)
                if end + 2 + size - offset > count:
                    break
                end += 2 + size
            chunk = data[offset:end]
        else:
            chunk = data[offset : offset + count]
        return struct.pack("<I", len(chunk)) + chunk

    def t_write(self, body: bytes) -> bytes:
        num, _offset, count = struct.unpack_from("<IQI", body)
        target = self.fid(num)
        if not target.writable:
            raise PermissionError(f"Virtual file is not open for writing: {target.path}")
        if sum(map(len, target.buf)) + count > MAX_WRITE_BYTES:
            raise NinepError("write request too large")
        target.buf.append(body[16 : 16 + count])
        target.data = None
        return struct.pack("<I", count)

    def t_clunk(self, body: bytes) -> bytes:
        (num,) = struct.unpack_from("<I", body)
        target = self.fids.pop(num, None)
        if target is None:
            raise NinepError("unknown fid")
        if target.buf and target.data is None:
            payload = b"".join(target.buf).decode("utf-8")
            self.vfs.exec_write(target.path, payload, self.scope())
        return b""

    def t_remove(self, body: bytes) -> bytes:
        (num,) = struct.unpack_from("<I", body)
        self.fids.pop(num, None)
        raise PermissionError("remove")

    def t_stat(self, body: bytes) -> bytes:
        (num,) = struct.unpack_from("<I", body)
        target = self.fid(num)
        entry = pack_stat(target.parts, target.is_dir, self.user, self.started)
        return struct.pack("<H", len(entry)) + entry

    def t_wstat(self, body: bytes) -> bytes:
        self.fid(struct.unpack_from("<I", body)[0])
        return b""  # accepted and ignored, so O_TRUNC opens (Linux truncates via wstat) work


HANDLERS = {
    Tversion: Session.t_version,
    Tauth: Session.t_auth,
    Tattach: Session.t_attach,
    Tflush: Session.t_flush,
    Twalk: Session.t_walk,
    Topen: Session.t_open,
    Tcreate: Session.t_create,
    Tread: Session.t_read,
    Twrite: Session.t_write,
    Tclunk: Session.t_clunk,
    Tremove: Session.t_remove,
    Tstat: Session.t_stat,
    Twstat: Session.t_wstat,
}


def _recv_exact(conn: socket.socket, size: int) -> bytes | None:
    chunks: list[bytes] = []
    left = size
    while left:
        chunk = conn.recv(left)
        if not chunk:
            return None
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def serve_connection(conn: socket.socket, vfs: RioVfs) -> None:
    """Answer 9P messages on ``conn`` one at a time until the client hangs up."""
    session = Session(vfs)
    with conn:
        while True:
            head = _recv_exact(conn, 4)
            if head is None:
                return
            (size,) = struct.unpack("<I", head)
            if size < 7 or size > session.msize:
                return
            msg = _recv_exact(conn, size - 4)
            if msg is None:
                return
            kind, tag = struct.unpack_from("<BH", msg)
            rkind, body = session.handle(kind, msg[3:])
            conn.sendall(struct.pack("<IBH", 7 + len(body), rkind, tag) + body)


class NinepServer:
    """Listen on a ``0600`` Unix socket inside a private (``0700``) directory."""

    def __init__(self, vfs: RioVfs, path: Path) -> None:
        self.vfs = vfs
        self.path = path
        parent = path.parent
        if not parent.exists():
            parent.mkdir(mode=0o700, parents=True)
        if stat.S_IMODE(parent.stat().st_mode) & 0o077:
            raise PermissionError(f"Socket directory must be private (0700): {parent}")
        if path.is_socket():
            path.unlink()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            self.sock.bind(str(path))
        finally:
            os.umask(old)
        os.chmod(path, 0o600)
        self.sock.listen()
        self.sock.settimeout(0.2)
        self._closed = threading.Event()

    def serve_forever(self) -> None:
        """Accept connections, one thread each, until ``close``."""
        while not self._closed.is_set():
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(None)
            threading.Thread(
                target=serve_connection, args=(conn, self.vfs), name="rio-9p", daemon=True
            ).start()

    def close(self) -> None:
        self._closed.set()
        self.sock.close()
        with suppress(OSError):
            self.path.unlink()
