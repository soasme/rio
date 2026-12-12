"""Regression tests for the third review batch (broker, OAuth, exec, extensions, IMDS)."""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from rio import agents, net
from rio.acp_broker import McpSocketBroker
from rio.agents import Run
from rio.extensions import ExtensionRuntime
from rio.extensions.runtime import ExtensionError
from rio.extensions.types import ExtensionContext
from rio.mcp_oauth import McpAuthError, _require_secure


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.2/token",
        "https://localhost./token",
        "https://[::ffff:127.0.0.1]/token",
        "https://0.0.0.0/token",
        "https://2130706433/token",
        "https://api.localhost/token",
    ],
)
def test_remote_oauth_cannot_redirect_to_loopback_aliases(url: str) -> None:
    with pytest.raises(McpAuthError, match="loopback"):
        _require_secure(url, allow_loopback=False)
    _require_secure("https://auth.example.com/token", allow_loopback=False)


def test_imds_ipv6_is_metadata() -> None:
    assert net._is_metadata_target("fd00:ec2::254")
    assert net._is_metadata_target("fd00:ec2:0::254")
    assert not net._is_metadata_target("fd00:ec2::1")


def test_exec_replaces_invalid_utf8(tmp_path: Path) -> None:
    runtime = ExtensionRuntime()
    ctx = ExtensionContext(cwd=tmp_path, run_dir=tmp_path, run_id="t", mode="mcp", runtime=runtime)
    result = ctx.exec("printf 'a\\377b'", timeout_s=10)
    assert result.returncode == 0
    assert result.stdout == "a�b"


def test_duplicate_extension_name_is_rejected() -> None:
    runtime = ExtensionRuntime()
    runtime.load_setup("foo", lambda rio: None)
    with pytest.raises(ExtensionError, match="already loaded"):
        runtime.load_setup("foo", lambda rio: None)


def test_codex_forwards_rio_env_to_mcp_server_by_name(tmp_path: Path) -> None:
    run = Run(task="t", cwd=tmp_path, home=tmp_path, extension_flags={"x": True})
    launch = agents.codex(run)
    assert 'mcp_servers.rio.env_vars=["RIO_EXT_FLAGS", "RIO_INBOX_KEY"]' in launch.argv
    assert launch.env["RIO_EXT_FLAGS"] == '{"x": true}'


def test_broker_survives_deeply_nested_json(tmp_path: Path) -> None:
    broker = McpSocketBroker({})
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(str(broker.path))
            s.sendall(b"[" * 200_000 + b"\n")
            s.recv(65536)
        assert broker._thread.is_alive()
    finally:
        broker.close()
