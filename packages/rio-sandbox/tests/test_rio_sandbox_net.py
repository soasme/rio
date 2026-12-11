from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

import rio_sandbox
from rio.cmd import CmdManager
from rio.extensions import ExtensionContext, ExtensionRuntime
from rio_sandbox import relay
from rio_sandbox.policy import (
    Grant,
    Policy,
    bwrap_argv,
    config_path,
    host_allowed,
    merge_net,
    pending_request,
    seatbelt_profile,
)
from rio_sandbox.proxy import Proxy, parse_target


def _sandbox_works() -> bool:
    if sys.platform == "darwin":
        return shutil.which("sandbox-exec") is not None
    if shutil.which("bwrap") is None:
        return False
    probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True)
    return probe.returncode == 0


needs_sandbox = pytest.mark.skipif(not _sandbox_works(), reason="no working OS sandbox")


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    path = config_path()
    path.parent.mkdir(parents=True)
    return path


@pytest.fixture
def server() -> Iterator[int]:
    """A TCP server that answers every connection with what it first received."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    stop = threading.Event()

    def serve() -> None:
        sock.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except OSError:
                continue
            with conn:
                conn.settimeout(2)
                try:
                    data = conn.recv(65536)
                    conn.sendall(b"echo:" + data)
                except OSError:
                    pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield sock.getsockname()[1]
    stop.set()
    thread.join()
    sock.close()


# --- policy -------------------------------------------------------------------


def test_host_patterns() -> None:
    net = ["github.com", "*.pypi.org"]
    assert host_allowed(net, "GitHub.com.")
    assert host_allowed(net, "files.pypi.org")
    assert not host_allowed(net, "pypi.org")
    assert not host_allowed(net, "evil-github.com")
    assert host_allowed("allow", "x") and not host_allowed("deny", "x")


def test_grants_only_add() -> None:
    assert merge_net("allow", ["a"]) == "allow"
    assert merge_net("deny", []) == "deny"
    assert merge_net("deny", ["a"]) == ["a"]
    assert merge_net(["a"], ["b", "a"]) == ["a", "b"]


def test_grant_applies_to_its_workspace(config: Path, tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    config.write_text(
        json.dumps(
            {
                "net": "deny",
                "repos": {
                    str(tmp_path): {"net": ["outer.example"]},
                    str(repo): {"net": ["Inner.example"], "write": [str(tmp_path / "w")]},
                },
            }
        )
    )
    base = Policy.load()
    assert config.parent.resolve() in base.deny_read
    inner = base.for_workspace(repo / "sub")
    assert inner.net == ["inner.example"]
    assert (tmp_path / "w").resolve() in inner.write
    assert inner.deny_read == base.deny_read
    assert base.for_workspace(tmp_path).net == ["outer.example"]
    assert base.for_workspace(Path("/")).net == "deny"


def test_pending_request(config: Path, tmp_path: Path) -> None:
    (tmp_path / ".rio").mkdir()
    assert pending_request(Policy.load(), tmp_path) is None
    (tmp_path / ".rio" / "sandbox.json").write_text(json.dumps({"net": ["npmjs.org"]}))
    assert pending_request(Policy.load(), tmp_path) == Grant(net=["npmjs.org"])
    config.write_text(json.dumps({"repos": {str(tmp_path): {"net": ["npmjs.org"]}}}))
    assert pending_request(Policy.load(), tmp_path) is None
    (tmp_path / ".rio" / "sandbox.json").write_text(json.dumps({"net": ["*"]}))
    assert pending_request(Policy.load(), tmp_path) == Grant(net=["*"])


def test_profiles_route_hosts_through_the_proxy(tmp_path: Path) -> None:
    policy = Policy(net=["github.com"])
    profile = seatbelt_profile(policy, tmp_path, tmp_path, proxy_port=4242)
    assert profile.splitlines()[-2:] == [
        "(deny network*)",
        '(allow network-outbound (remote ip "localhost:4242"))',
    ]
    with pytest.raises(ValueError, match="proxy port"):
        seatbelt_profile(policy, tmp_path, tmp_path)
    argv = bwrap_argv(policy, tmp_path, tmp_path, tmp_path, "make", ["relay"], tmp_path / "p")
    assert "--unshare-net" in argv
    assert argv[-4:] == ["relay", "bash", "-c", "make"]


# --- grant command --------------------------------------------------------------


def _ctx(cwd: Path) -> ExtensionContext:
    run_dir = cwd / "run"
    run_dir.mkdir(exist_ok=True)
    return ExtensionContext(
        cwd=cwd, run_dir=run_dir, run_id="r", mode="mcp", runtime=ExtensionRuntime()
    )


def test_grant_command(
    config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    repo = tmp_path / "repo"
    (repo / ".rio").mkdir(parents=True)
    config.write_text(json.dumps({"net": "deny"}))
    assert rio_sandbox.grant([], _ctx(repo)) == 1
    request = {"net": ["registry.npmjs.org"], "write": ["~/.npm"]}
    (repo / ".rio" / "sandbox.json").write_text(json.dumps(request))
    assert b"not granted" in rio_sandbox._pending_note(Policy.load(), repo)

    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    assert rio_sandbox.grant([], _ctx(repo)) == 1
    assert "repos" not in json.loads(config.read_text())

    assert rio_sandbox.grant(["-y"], _ctx(repo)) == 0
    saved = json.loads(config.read_text())
    assert saved["net"] == "deny"
    assert saved["repos"] == {str(repo.resolve()): request}
    assert rio_sandbox._pending_note(Policy.load(), repo) == b""
    assert rio_sandbox.grant([], _ctx(repo)) == 0
    assert "already granted" in capsys.readouterr().out


# --- proxy and relay --------------------------------------------------------------


def test_parse_target() -> None:
    assert parse_target("CONNECT example.com:443 HTTP/1.1") == ("CONNECT", "example.com", 443, "")
    assert parse_target("GET http://h:8/a?b=1 HTTP/1.1") == ("GET", "h", 8, "/a?b=1")
    with pytest.raises(ValueError):
        parse_target("GET /relative HTTP/1.1")


def _ask(sock: socket.socket, request: bytes) -> bytes:
    with sock:
        sock.settimeout(5)
        sock.sendall(request)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
            if b"echo:" in data or b"rio-sandbox:" in data:
                break
        return data


def test_proxy_filters_hosts(server: int) -> None:
    proxy = Proxy(["localhost"])
    try:
        addr = ("127.0.0.1", proxy.port)
        tunnel = socket.create_connection(addr)
        tunnel.sendall(f"CONNECT localhost:{server} HTTP/1.1\r\n\r\n".encode())
        reply = _ask(tunnel, b"hello")
        assert reply.startswith(b"HTTP/1.1 200") and reply.endswith(b"echo:hello")

        denied = _ask(
            socket.create_connection(addr), f"CONNECT 127.0.0.1:{server} HTTP/1.1\r\n\r\n".encode()
        )
        assert denied.startswith(b"HTTP/1.1 403") and b"127.0.0.1 is not in" in denied

        plain = _ask(
            socket.create_connection(addr),
            f"GET http://localhost:{server}/x HTTP/1.1\r\nHost: h\r\n"
            "Proxy-Connection: keep-alive\r\n\r\n".encode(),
        )
        assert plain.startswith(b"echo:GET /x HTTP/1.1\r\nHost: h\r\nConnection: close")
    finally:
        proxy.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_relay_forwards_to_the_unix_proxy(server: int, tmp_path: Path) -> None:
    sock_path = Path("/tmp") / f"rio-sb-test-{_free_port()}.sock"
    proxy = Proxy(["localhost"], unix_path=sock_path)
    port = _free_port()
    client = (
        "import socket,time\n"
        "for _ in range(50):\n"
        f"    try: s = socket.create_connection(('127.0.0.1', {port})); break\n"
        "    except OSError: time.sleep(0.05)\n"
        f"s.sendall(b'CONNECT localhost:{server} HTTP/1.1\\r\\n\\r\\nhi')\n"
        "time.sleep(0.3); print(s.recv(4096))\n"
    )
    try:
        out = subprocess.run(
            [
                sys.executable,
                "-I",
                relay.__file__,
                str(sock_path),
                str(port),
                sys.executable,
                "-c",
                client,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert "200 Connection established" in out.stdout and "echo:hi" in out.stdout
    finally:
        proxy.close()
    assert not sock_path.exists()


# --- end to end in the OS sandbox ---------------------------------------------------


def _run(tmp_path: Path, command: str) -> str:
    rt = ExtensionRuntime()
    rt.load_path(Path(rio_sandbox.__file__))
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    ctx = ExtensionContext(cwd=workspace, run_dir=workspace, run_id="r", mode="mcp", runtime=rt)
    manager = CmdManager(workspace, workspace / "out", extensions=rt, ext_ctx=ctx)
    try:
        n = manager.clone()
        manager.ctl(n, f"exec {command}")
        manager.wait(n)
        return manager.data(n) + manager.stderr(n)
    finally:
        manager.close()
        rt.close_backend()


_PROBE = """
import os, socket
from urllib.parse import urlsplit
p = urlsplit(os.environ['HTTPS_PROXY'])
for host in ('localhost', '127.0.0.1'):
    s = socket.create_connection((p.hostname, p.port), timeout=5)
    s.sendall(f'CONNECT {host}:PORT HTTP/1.1\\r\\n\\r\\n'.encode())
    print(host, s.recv(4096).split(b'\\r\\n')[0].decode())
try:
    socket.create_connection(('127.0.0.1', PORT), timeout=2)
    print('direct connected')
except OSError:
    print('direct denied')
"""


@needs_sandbox
@pytest.mark.parametrize("source", ["global", "grant"])
def test_hosts_reach_the_network_only_through_the_proxy(
    config: Path, tmp_path: Path, server: int, source: str
) -> None:
    ws = (tmp_path / "ws").resolve()
    if source == "global":
        config.write_text(json.dumps({"net": ["localhost"]}))
    else:
        config.write_text(json.dumps({"net": "deny", "repos": {str(ws): {"net": ["localhost"]}}}))
    ws.mkdir()
    # Inside the workspace: on Linux the rest of /tmp is a private tmpfs.
    (ws / "probe.py").write_text(_PROBE.replace("PORT", str(server)))
    out = _run(tmp_path, f"{sys.executable} -I probe.py")
    assert "localhost HTTP/1.1 200 Connection established" in out
    assert "127.0.0.1 HTTP/1.1 403 Forbidden" in out
    assert "direct denied" in out


@needs_sandbox
def test_commands_cannot_touch_rio_config(config: Path, tmp_path: Path) -> None:
    config.write_text('{"write": ["~/marker-c0nfig"]}')
    ext = config.parent / "extensions"
    out = _run(tmp_path, f"cat {config}; mkdir -p {ext} && echo x > {ext}/evil.py")
    # macOS denies both; Linux shows an empty private tmpfs that never reaches the host.
    assert "marker-c0nfig" not in out
    assert not (ext / "evil.py").exists()


@needs_sandbox
def test_ungranted_request_is_reported(config: Path, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / ".rio").mkdir(parents=True)
    (ws / ".rio" / "sandbox.json").write_text(json.dumps({"net": ["*"]}))
    out = _run(tmp_path, "echo ran")
    assert "ran" in out and "sandbox-grant" in out
