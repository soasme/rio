from __future__ import annotations

import base64
import json
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

import rio_sandbox
import rio_sandbox.proxy
from rio.cmd import CmdManager
from rio.extensions import ExtensionContext, ExtensionRuntime
from rio_sandbox.ca import CA
from rio_sandbox.policy import Policy, Secret, config_path
from rio_sandbox.proxy import Proxy, inject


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


# --- policy -------------------------------------------------------------------


def test_secrets_parse(config: Path) -> None:
    config.write_text(
        json.dumps({"secrets": {"GH_TOKEN": {"from": "env:GH_REAL", "hosts": ["API.github.com"]}}})
    )
    policy = Policy.load()
    [secret] = policy.secrets
    assert secret == Secret("GH_TOKEN", "env:GH_REAL", ["api.github.com"])
    assert secret.placeholder == "rio-secret-GH_TOKEN"
    assert secret.sent_to("api.github.com") and not secret.sent_to("github.com")
    assert policy.needs_proxy
    assert not Policy(net="deny", secrets=policy.secrets).needs_proxy
    assert not Policy().needs_proxy


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"secrets": []}, "secrets must be an object"),
        ({"secrets": {"A-B": {"from": "env:X", "hosts": ["h"]}}}, "environment variable name"),
        ({"secrets": {"A": {"from": "file:x", "hosts": ["h"]}}}, "from must be"),
        ({"secrets": {"A": {"from": "env:", "hosts": ["h"]}}}, "env: needs"),
        ({"secrets": {"A": {"from": "env:X", "hosts": []}}}, "at least one host"),
        ({"secrets": {"A": {"from": "env:X"}}}, "at least one host"),
        ({"secrets": {"A": {"from": "env:X", "hosts": ["h"], "x": 1}}}, "unknown keys"),
    ],
)
def test_bad_secrets_are_rejected(config: Path, raw: object, message: str) -> None:
    config.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match=message):
        Policy.load()


def test_secret_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REAL", "from-env")
    assert Secret("T", "env:REAL", ["h"]).resolve() == "from-env"
    assert Secret("T", "cmd:echo ' from-cmd '", ["h"]).resolve() == "from-cmd"
    with pytest.raises(OSError, match="exited 3"):
        Secret("T", "cmd:exit 3", ["h"]).resolve()
    with pytest.raises(OSError, match="is empty"):
        Secret("T", "env:RIO_SANDBOX_UNSET_VAR", ["h"]).resolve()


def test_command_env_holds_placeholders_only() -> None:
    secrets = [Secret("GH_TOKEN", "env:GH_REAL", ["h"]), Secret("NPM", "cmd:x", ["h"])]
    env = rio_sandbox.command_env(
        {"GH_REAL": "real", "GH_TOKEN": "real", "PATH": "/bin", "no_proxy": "*"}, secrets
    )
    assert env == {"PATH": "/bin", "GH_TOKEN": "rio-secret-GH_TOKEN", "NPM": "rio-secret-NPM"}


def test_inject() -> None:
    basic = base64.b64encode(b"x:rio-secret-T").decode()
    head = "\r\n".join(
        [
            "GET /a?token=rio-secret-T HTTP/1.1",
            "Authorization: Bearer rio-secret-T",
            f"authorization: basic {basic}",
            "X-Other: rio-secret-U",
        ]
    )
    out = inject(head, [("rio-secret-T", "real")]).split("\r\n")
    assert out[0] == "GET /a?token=real HTTP/1.1"
    assert out[1] == "Authorization: Bearer real"
    assert out[2] == f"authorization: Basic {base64.b64encode(b'x:real').decode()}"
    assert out[3] == "X-Other: rio-secret-U"


# --- proxy ---------------------------------------------------------------------


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[int, CA]]:
    """A TLS server for ``localhost`` that echoes each request head; the proxy trusts it."""
    site_ca = CA()
    context = site_ca.server_context("localhost")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    stop = threading.Event()

    def serve() -> None:
        sock.settimeout(0.2)
        while not stop.is_set():
            try:
                raw, _ = sock.accept()
            except OSError:
                continue
            try:
                raw.settimeout(5)
                with context.wrap_socket(raw, server_side=True) as conn:
                    head = b""
                    while b"\r\n\r\n" not in head:
                        chunk = conn.recv(4096)
                        if not chunk:
                            break
                        head += chunk
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nConnection: close\r\n"
                        + f"Content-Length: {len(head)}\r\n\r\n".encode()
                        + head
                    )
            except (OSError, ssl.SSLError):
                pass

    def trust_site() -> ssl.SSLContext:
        ctx = ssl.create_default_context(cadata=site_ca.cert_pem.decode())
        ctx.set_alpn_protocols(["http/1.1"])
        return ctx

    monkeypatch.setattr(rio_sandbox.proxy, "upstream_context", trust_site)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield sock.getsockname()[1], site_ca
    stop.set()
    thread.join()
    sock.close()


def _https_via_proxy(proxy: Proxy, port: int, trust: bytes, header: str) -> str:
    raw = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
    raw.sendall(f"CONNECT localhost:{port} HTTP/1.1\r\n\r\n".encode())
    assert raw.recv(4096).startswith(b"HTTP/1.1 200")
    ctx = ssl.create_default_context(cadata=trust.decode())
    with ctx.wrap_socket(raw, server_hostname="localhost") as tls:
        tls.sendall(f"GET /x HTTP/1.1\r\nHost: localhost\r\n{header}\r\n\r\n".encode())
        data = b""
        while chunk := tls.recv(65536):
            data += chunk
    return data.decode()


def test_proxy_injects_only_for_secret_hosts(
    monkeypatch: pytest.MonkeyPatch, upstream: tuple[int, CA]
) -> None:
    port, site_ca = upstream
    monkeypatch.setenv("REAL", "s3cr3t")
    scoped = Proxy(["localhost"], secrets=[Secret("T", "env:REAL", ["localhost"])])
    try:
        assert scoped.ca is not None
        echoed = _https_via_proxy(scoped, port, scoped.ca.cert_pem, "Authorization: rio-secret-T")
        assert "Authorization: s3cr3t" in echoed and "Connection: close" in echoed
        # The proxy's CA is the only one that works: the site's own certificate is not shown.
        with pytest.raises(ssl.SSLError):
            _https_via_proxy(scoped, port, site_ca.cert_pem, "X: y")
    finally:
        scoped.close()

    elsewhere = Proxy(["localhost"], secrets=[Secret("T", "env:REAL", ["api.example"])])
    try:
        # Not a secret host: an end-to-end tunnel to the real site, nothing replaced.
        echoed = _https_via_proxy(elsewhere, port, site_ca.cert_pem, "Authorization: rio-secret-T")
        assert "Authorization: rio-secret-T" in echoed and "s3cr3t" not in echoed
    finally:
        elsewhere.close()


# --- end to end in the OS sandbox ---------------------------------------------------

_PROBE = """
import os, ssl, urllib.request
print('env', os.environ['T'], os.environ.get('REAL', 'unset'))
ctx = ssl.create_default_context(cafile=os.environ['SSL_CERT_FILE'])
r = urllib.request.Request('https://localhost:PORT/x', headers={'X-Tok': os.environ['T']})
print(urllib.request.urlopen(r, context=ctx).read().decode())
"""


@needs_sandbox
@pytest.mark.parametrize("net", ["allow", ["localhost"]])
def test_command_sends_secret_it_never_sees(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upstream: tuple[int, CA],
    net: object,
) -> None:
    port, _ = upstream
    monkeypatch.setenv("REAL", "s3cr3t")
    secrets = {"T": {"from": "env:REAL", "hosts": ["localhost"]}}
    config.write_text(json.dumps({"net": net, "secrets": secrets}))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "probe.py").write_text(_PROBE.replace("PORT", str(port)))
    rt = ExtensionRuntime()
    rt.load_path(Path(rio_sandbox.__file__))
    ctx = ExtensionContext(cwd=ws, run_dir=ws, run_id="r", mode="mcp", runtime=rt)
    manager = CmdManager(ws, ws / "out", extensions=rt, ext_ctx=ctx)
    try:
        n = manager.clone()
        manager.ctl(n, f"exec {sys.executable} -I probe.py; env > env.txt")
        manager.wait(n)
        out = manager.data(n) + manager.stderr(n)
    finally:
        manager.close()
        rt.close_backend()
    assert "env rio-secret-T unset" in out
    assert "X-Tok: s3cr3t" in out
    assert "s3cr3t" not in (ws / "env.txt").read_text()
