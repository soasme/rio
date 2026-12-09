"""9P2000 server over the OAFS tree, driven by a tiny in-test 9P client."""

from __future__ import annotations

import json
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
from collections.abc import Generator
from pathlib import Path

import pytest

from rio.mcp import Server
from rio.ninep import DMDIR, QTDIR, NinepServer, pack_str

NOTAG = 0xFFFF
NOFID = 0xFFFFFFFF


class Client:
    """Minimal synchronous 9P2000 client."""

    def __init__(self, path: Path) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(path))
        self.tag = 0

    def rpc(self, kind: int, body: bytes, tag: int | None = None) -> tuple[int, bytes]:
        if tag is None:
            self.tag += 1
            tag = self.tag
        self.sock.sendall(struct.pack("<IBH", 7 + len(body), kind, tag) + body)
        (size,) = struct.unpack("<I", self._recv(4))
        msg = self._recv(size - 4)
        rkind, rtag = struct.unpack_from("<BH", msg)
        assert rtag == tag
        return rkind, msg[3:]

    def _recv(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = self.sock.recv(size - len(data))
            assert chunk
            data += chunk
        return data

    def ok(self, kind: int, body: bytes) -> bytes:
        rkind, rbody = self.rpc(kind, body)
        if rkind == 107:
            raise OSError(_str(rbody, 0)[0])
        assert rkind == kind + 1
        return rbody

    def version(self) -> tuple[int, str]:
        rbody = self.ok(100, struct.pack("<I", 8192) + pack_str("9P2000"))
        return struct.unpack_from("<I", rbody)[0], _str(rbody, 4)[0]

    def attach(self, fid: int = 0) -> bytes:
        return self.ok(104, struct.pack("<II", fid, NOFID) + pack_str("me") + pack_str(""))

    def walk(self, fid: int, newfid: int, *names: str) -> list[bytes]:
        body = struct.pack("<IIH", fid, newfid, len(names)) + b"".join(map(pack_str, names))
        rbody = self.ok(110, body)
        (count,) = struct.unpack_from("<H", rbody)
        return [rbody[2 + 13 * i : 15 + 13 * i] for i in range(count)]

    def open(self, fid: int, mode: int) -> None:
        self.ok(112, struct.pack("<IB", fid, mode))

    def read(self, fid: int, offset: int = 0, count: int = 4096) -> bytes:
        rbody = self.ok(116, struct.pack("<IQI", fid, offset, count))
        (n,) = struct.unpack_from("<I", rbody)
        return rbody[4 : 4 + n]

    def read_all(self, fid: int) -> bytes:
        out = b""
        while chunk := self.read(fid, len(out)):
            out += chunk
        return out

    def write(self, fid: int, data: bytes) -> int:
        return struct.unpack("<I", self.ok(118, struct.pack("<IQI", fid, 0, len(data)) + data))[0]

    def clunk(self, fid: int) -> None:
        self.ok(120, struct.pack("<I", fid))

    def stat(self, fid: int) -> dict[str, object]:
        return parse_stat(self.ok(124, struct.pack("<I", fid))[2:])[0]

    def cat(self, *names: str, fid: int = 9) -> str:
        self.walk(0, fid, *names)
        self.open(fid, 0)
        try:
            return self.read_all(fid).decode()
        finally:
            self.clunk(fid)


def _str(data: bytes, pos: int) -> tuple[str, int]:
    (size,) = struct.unpack_from("<H", data, pos)
    return data[pos + 2 : pos + 2 + size].decode(), pos + 2 + size


def parse_stat(data: bytes) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    pos = 0
    while pos < len(data):
        (size,) = struct.unpack_from("<H", data, pos)
        qtype = data[pos + 8]
        (mode,) = struct.unpack_from("<I", data, pos + 21)
        name, _ = _str(data, pos + 41)
        entries.append({"name": name, "qtype": qtype, "mode": mode})
        pos += 2 + size
    return entries


@pytest.fixture
def served() -> Generator[tuple[Path, Server], None, None]:
    base = Path(tempfile.mkdtemp(prefix="r9", dir="/tmp"))
    work = base / "work"
    (work / "sub").mkdir(parents=True)
    (work / "a.txt").write_text("x")
    server = Server(work, base / "run" / "out", servers={})
    sock = base / "s" / "9p.sock"
    listener = NinepServer(server.vfs, sock)
    thread = threading.Thread(target=listener.serve_forever, daemon=True)
    thread.start()
    yield sock, server
    listener.close()
    thread.join(5)
    server.close()
    shutil.rmtree(base, ignore_errors=True)


@pytest.fixture
def client(served: tuple[Path, Server]) -> Client:
    c = Client(served[0])
    assert c.version()[1] == "9P2000"
    c.attach()
    return c


def test_socket_is_private(served: tuple[Path, Server]) -> None:
    sock = served[0]
    assert stat.S_IMODE(sock.stat().st_mode) == 0o600
    assert stat.S_IMODE(sock.parent.stat().st_mode) == 0o700


def test_refuses_shared_socket_dir(served: tuple[Path, Server]) -> None:
    shared = Path(tempfile.mkdtemp(prefix="r9", dir="/tmp"))
    shared.chmod(0o755)
    try:
        with pytest.raises(PermissionError):
            NinepServer(served[1].vfs, shared / "9p.sock")
    finally:
        shutil.rmtree(shared)


def test_version_and_attach(served: tuple[Path, Server]) -> None:
    c = Client(served[0])
    msize, version = c.version()
    assert (msize, version) == (8192, "9P2000")
    assert c.attach()[0] == QTDIR
    assert c.stat(0)["mode"] == DMDIR | 0o777


def test_read_manifest(client: Client) -> None:
    manifest = json.loads(client.cat("srv", "oafs"))
    assert manifest["protocol"] == "oafs"


def test_list_root_and_dirs(client: Client) -> None:
    client.walk(0, 5)
    client.open(5, 0)
    entries = parse_stat(client.read_all(5))
    names = {e["name"] for e in entries}
    assert {"fs", "dev", "cmd", "srv", "mnt", "doc"} <= names
    assert all(e["qtype"] == QTDIR and e["mode"] == DMDIR | 0o777 for e in entries)
    client.walk(0, 1, "fs")
    client.open(1, 0)
    fs = {e["name"]: e["qtype"] for e in parse_stat(client.read_all(1))}
    assert fs == {"a.txt": 0, "sub": QTDIR}


def test_dir_read_returns_whole_entries(client: Client) -> None:
    client.walk(0, 1, "dev")
    client.open(1, 0)
    first = client.read(1, 0, 100)
    assert len(parse_stat(first)) == 1
    rest = client.read_all(1)
    assert {e["name"] for e in parse_stat(rest)} >= {"null", "time", "random"}


def test_cmd_submit_and_wait(client: Client) -> None:
    client.walk(0, 1, "cmd")
    client.open(1, 2)
    assert client.write(1, b"echo hi") == 7
    assert client.read_all(1).decode() == "/cmd/0001\n"
    client.clunk(1)
    qids = client.walk(0, 2, "cmd", "0001", "wait")
    assert [q[0] for q in qids] == [QTDIR, QTDIR, 0]
    client.open(2, 0)
    assert "hi" in client.read_all(2).decode()
    client.clunk(2)
    client.walk(0, 3, "cmd", "0001")
    client.open(3, 0)
    assert {e["name"] for e in parse_stat(client.read_all(3))} == {
        "status",
        "output",
        "wait",
        "ctl",
    }


def test_clunk_dispatches_pending_write(client: Client) -> None:
    client.walk(0, 1, "cmd", "new")
    client.open(1, 1)
    client.write(1, b"sleep 30")
    client.clunk(1)
    client.walk(0, 2, "cmd", "0001", "ctl")
    client.open(2, 1)
    client.write(2, b"kill")
    client.clunk(2)
    assert "cancelled" in client.cat("cmd", "0001", "status")


def test_missing_path_errors_at_read(client: Client) -> None:
    client.walk(0, 1, "nope", "deeper")
    client.open(1, 0)
    with pytest.raises(OSError, match="file does not exist"):
        client.read(1)


def test_write_requires_write_mode(client: Client) -> None:
    client.walk(0, 1, "dev", "null")
    client.open(1, 0)
    with pytest.raises(OSError, match="permission denied"):
        client.write(1, b"x")
    client.walk(0, 2, "srv", "oafs")
    client.open(2, 1)
    client.write(2, b"x")
    with pytest.raises(OSError, match="permission denied"):
        client.read(2)


def test_traversal_rejected(client: Client) -> None:
    for name in ("..", ".", "a/b", ""):
        with pytest.raises(OSError, match="permission denied"):
            client.walk(0, 1, name)
    assert len(client.walk(0, 1, "fs", "..", "etc")) == 1  # partial walk: newfid not bound
    with pytest.raises(OSError, match="unknown fid"):
        client.stat(1)


def test_read_unopened_fid(client: Client) -> None:
    client.walk(0, 1, "dev", "time")
    with pytest.raises(OSError, match="file not open"):
        client.read(1)
    client.clunk(1)
    with pytest.raises(OSError, match="unknown fid"):
        client.stat(1)


@pytest.mark.skipif(shutil.which("9p") is None, reason="plan9port 9p not installed")
def test_plan9port_client(served: tuple[Path, Server]) -> None:
    addr = f"unix!{served[0]}"
    out = subprocess.run(
        ["9p", "-a", addr, "read", "srv/oafs"], capture_output=True, text=True, timeout=30
    )
    assert json.loads(out.stdout)["protocol"] == "oafs"
    ls = subprocess.run(["9p", "-a", addr, "ls", "/"], capture_output=True, text=True, timeout=30)
    assert "cmd" in ls.stdout.split()
