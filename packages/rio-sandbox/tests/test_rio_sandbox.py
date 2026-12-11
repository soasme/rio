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
from rio.extensions import CmdStartRequest, ExtensionContext, ExtensionRuntime
from rio_sandbox.policy import Policy, bwrap_argv, config_path, seatbelt_profile


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    path = config_path()
    path.parent.mkdir(parents=True)
    return path


def test_defaults_without_a_file(config: Path) -> None:
    policy = Policy.load()
    assert policy.net == "allow"
    assert Path("~/.ssh").expanduser().resolve() in policy.deny_read
    assert Path("~/.cache").expanduser().resolve() in policy.write


def test_lists_extend_defaults(config: Path, tmp_path: Path) -> None:
    config.write_text(json.dumps({"write": [str(tmp_path)], "deny_read": ["~/x"], "net": "deny"}))
    policy = Policy.load()
    assert policy.net == "deny"
    assert tmp_path.resolve() in policy.write and len(policy.write) == 3
    assert Path("~/x").expanduser().resolve() in policy.deny_read
    assert Path("~/.aws").expanduser().resolve() in policy.deny_read


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ({"net": "localhost"}, "net must be"),
        ({"net": [""]}, "net must be a list"),
        ({"repos": []}, "repos must be an object"),
        ({"repos": {"~/x": {"deny_read": []}}}, "unknown keys"),
        ({"writes": []}, "unknown keys"),
        ({"write": "~/x"}, "write must be a list"),
        ([], "JSON object"),
    ],
)
def test_bad_policies_are_rejected(config: Path, raw: object, message: str) -> None:
    config.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match=message):
        Policy.load()


def test_seatbelt_profile_orders_rules(tmp_path: Path) -> None:
    policy = Policy(write=[tmp_path / "w"], deny_read=[tmp_path / "s"], net="deny")
    profile = seatbelt_profile(policy, tmp_path / "ws", tmp_path / "tmp")
    lines = profile.splitlines()
    assert lines[:3] == ["(version 1)", "(allow default)", "(deny file-write*)"]
    assert f'(subpath "{tmp_path / "ws"}")' in profile
    assert profile.index("(allow file-write*") < profile.index("(deny file-read* file-write*")
    assert lines[-1] == "(deny network*)"
    assert "(deny network*)" not in seatbelt_profile(Policy(), tmp_path, tmp_path)


def test_bwrap_binds_hides_and_unshares(tmp_path: Path) -> None:
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    secret_file = tmp_path / "token"
    secret_file.write_text("t")
    policy = Policy(deny_read=[secret_dir, secret_file, tmp_path / "missing"], net="deny")
    argv = bwrap_argv(policy, tmp_path, tmp_path / "tmp", tmp_path, "make")
    assert argv[:5] == ["bwrap", "--ro-bind", "/", "/", "--dev"]
    i = argv.index("--bind")
    assert argv[i : i + 3] == ["--bind", str(tmp_path), str(tmp_path)]
    joined = " ".join(argv)
    assert f"--tmpfs {secret_dir}" in joined
    assert f"--ro-bind /dev/null {secret_file}" in joined
    assert "missing" not in joined
    assert "--unshare-net" in argv
    assert argv[-4:] == ["--", "bash", "-c", "make"]


def _ctx(tmp_path: Path, rt: ExtensionRuntime | None = None) -> ExtensionContext:
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    return ExtensionContext(
        cwd=tmp_path, run_dir=run_dir, run_id="r", mode="mcp", runtime=rt or ExtensionRuntime()
    )


def _req(tmp_path: Path) -> CmdStartRequest:
    return CmdStartRequest(
        command="true",
        cwd=tmp_path,
        rel_cwd="",
        env={},
        timeout_s=10,
        out_path=tmp_path / "o",
        err_path=tmp_path / "e",
    )


def test_no_sandbox_means_no_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    for platform in ("darwin", "linux"):
        with pytest.raises(OSError, match="refusing to run unsandboxed"):
            rio_sandbox.command_argv(Policy(), _req(tmp_path), _ctx(tmp_path), platform=platform)
    with pytest.raises(OSError, match="no sandbox for platform"):
        rio_sandbox.command_argv(Policy(), _req(tmp_path), _ctx(tmp_path), platform="win32")


def _sandbox_works() -> bool:
    if sys.platform == "darwin":
        return shutil.which("sandbox-exec") is not None
    if shutil.which("bwrap") is None:
        return False
    probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True)
    return probe.returncode == 0


needs_sandbox = pytest.mark.skipif(not _sandbox_works(), reason="no working OS sandbox")


@pytest.fixture
def listener() -> Iterator[int]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    stop = threading.Event()

    def accept() -> None:
        server.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = server.accept()
                conn.close()
            except OSError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1]
    stop.set()
    server.close()


def _run(tmp_path: Path, command: str) -> tuple[str, str]:
    """Run one /cmd command through Rio with rio_sandbox loaded; return (data, wait)."""
    rt = ExtensionRuntime()
    rt.load_path(Path(rio_sandbox.__file__))
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    ctx = _ctx(workspace, rt)
    manager = CmdManager(workspace, workspace / "out", extensions=rt, ext_ctx=ctx)
    try:
        n = manager.clone()
        manager.ctl(n, f"exec {command}")
        wait = manager.wait(n)
        return manager.data(n) + manager.stderr(n), wait
    finally:
        manager.close()
        rt.close_backend()


@needs_sandbox
def test_commands_write_only_where_allowed(config: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    out, _ = _run(
        tmp_path,
        f"echo a > in.txt && echo in-ok; echo b > {outside}/x.txt || echo out-denied; "
        'echo c > "$TMPDIR/t" && echo tmp-ok',
    )
    assert "in-ok" in out and "out-denied" in out and "tmp-ok" in out
    assert not (outside / "x.txt").exists()


@needs_sandbox
def test_secrets_are_unreadable(config: Path, tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key").write_text("hunter2")
    config.write_text(json.dumps({"deny_read": [str(secret)]}))
    out, _ = _run(tmp_path, f"cat {secret}/key || echo read-denied")
    assert "hunter2" not in out and "read-denied" in out


@needs_sandbox
@pytest.mark.parametrize("net", ["allow", "deny"])
def test_network_follows_policy(config: Path, tmp_path: Path, listener: int, net: str) -> None:
    config.write_text(json.dumps({"net": net}))
    probe = (
        f'{sys.executable} -c \'import socket; socket.create_connection(("127.0.0.1", {listener}),'
        ' timeout=2); print("connected")\' || echo net-denied'
    )
    out, _ = _run(tmp_path, probe)
    assert ("connected" in out) is (net == "allow")


def test_deny_closes_rio_net(config: Path, tmp_path: Path) -> None:
    config.write_text(json.dumps({"net": "deny"}))
    rt = ExtensionRuntime()
    rt.load_path(Path(rio_sandbox.__file__))
    backend = rt.backend()
    assert backend is not None and backend.net is not None
    with pytest.raises(PermissionError, match="closed by rio-sandbox"):
        backend.net.read(["tcp", "clone"], None, _ctx(tmp_path, rt))
    config.write_text(json.dumps({"net": "allow"}))
    rt2 = ExtensionRuntime()
    rt2.load_path(Path(rio_sandbox.__file__))
    backend2 = rt2.backend()
    assert backend2 is not None and backend2.net is None
