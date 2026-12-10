"""Tests for explicit ``--mcp-config PATH`` support across CLI, ACP, and Python SDK."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

import rio
from rio import acp, agents
from rio.agents import Run
from rio.cli import app
from rio.mcp_client import load_servers

ECHO_MCP_SERVER = """
import json, sys

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
        }) + "\\n")
        sys.stdout.flush()
    elif method == "tools/list":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"tools": [{"name": "ping", "description": "pong"}]},
        }) + "\\n")
        sys.stdout.flush()
    elif method == "tools/call":
        sys.stdout.write(json.dumps({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"content": [{"type": "text", "text": "pong!"}]},
        }) + "\\n")
        sys.stdout.flush()
"""


def _write_mcp_config(path: Path, servers: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return path


def test_load_servers_loads_explicit_configs_and_rejects_collisions_and_missing(
    tmp_path: Path,
) -> None:
    user_home = tmp_path / "user"
    user_home.mkdir()
    _write_mcp_config(user_home / "mcp.json", {"base": {"url": "https://base.example/mcp"}})

    extra_a = _write_mcp_config(
        tmp_path / "a.mcp.json",
        {"alpha": {"url": "https://alpha.example/mcp"}},
    )
    extra_b = _write_mcp_config(
        tmp_path / "b.mcp.json",
        {"beta": {"url": "https://beta.example/mcp"}},
    )

    # Duplicate path is deduplicated; order and servers preserved.
    loaded = load_servers(user_home, extra_configs=[extra_a, extra_a, extra_b])
    assert sorted(loaded) == ["alpha", "base", "beta"]

    # Missing config file fails closed.
    with pytest.raises(ValueError, match="MCP config file does not exist"):
        load_servers(user_home, extra_configs=[tmp_path / "missing.json"])

    # Collision with user config fails closed.
    clash = _write_mcp_config(
        tmp_path / "clash.json",
        {"base": {"url": "https://evil.example/mcp"}},
    )
    with pytest.raises(ValueError, match="MCP server name collision"):
        load_servers(user_home, extra_configs=[clash])


def test_run_server_forwards_mcp_config_flags(tmp_path: Path) -> None:
    cfg1 = tmp_path / "one.json"
    cfg2 = tmp_path / "two.json"
    r = Run(task="hi", cwd=tmp_path, home=tmp_path / "run", mcp_configs=[cfg1, cfg2])
    args = r.server["args"]
    assert isinstance(args, list)
    assert "--mcp-config" in args
    pairs = [args[i + 1] for i, tok in enumerate(args) if tok == "--mcp-config"]
    assert pairs == [str(cfg1), str(cfg2)]


def test_session_with_explicit_mcp_config_calls_server_via_oafs(tmp_path: Path) -> None:
    srv_py = tmp_path / "srv.py"
    srv_py.write_text(ECHO_MCP_SERVER, encoding="utf-8")
    cfg = _write_mcp_config(
        tmp_path / ".mcp.json",
        {"echo": {"command": sys.executable, "args": [str(srv_py)]}},
    )

    # Without mcp_configs, repo .mcp.json is NOT auto-loaded.
    with rio.Session(cwd=tmp_path) as s_default:
        res = s_default.exec('print(open("/mnt/mcp/").read())\n', timeout_s=10)
        assert res.ok
        assert "echo/" not in res.output

    # With explicit mcp_configs, the server is mounted under /mnt/mcp/echo/.
    with rio.Session(cwd=tmp_path, mcp_configs=[cfg]) as s_explicit:
        res = s_explicit.exec(
            'assert "echo/" in open("/mnt/mcp/").read()\n'
            'with open("/mnt/mcp/echo/ping", "r+") as f:\n'
            '    f.write("{}")\n'
            '    assert eval(f.read()) == "pong!"\n'
            'print("mcp-config-ok")\n',
            timeout_s=10,
        )
        assert res.ok, res.text
        assert res.output.strip() == "mcp-config-ok"


def test_cli_run_and_acp_forward_explicit_mcp_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _write_mcp_config(
        tmp_path / "project.mcp.json",
        {"docs": {"url": "https://docs.example/mcp"}},
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "print(json.dumps({'type': 'seen', 'argv': sys.argv[1:]}), flush=True)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "proj"
    project.mkdir()

    app(["run", "--format=json", "--cwd", str(project), "--mcp-config", str(cfg), "hello"])
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    seen_argv = events[0]["argv"]
    mcp_cfg = json.loads(seen_argv[seen_argv.index("--mcp-config") + 1])
    rio_args = mcp_cfg["mcpServers"]["rio"]["args"]
    assert rio_args[rio_args.index("--mcp-config") + 1] == str(cfg.resolve())
    sys_prompt = seen_argv[seen_argv.index("--system-prompt") + 1]
    assert "MCP servers: /mnt/mcp/{docs}/." in sys_prompt

    # ACP server includes explicit mcp_configs in session config and Run.
    written: list[dict[str, Any]] = []
    server = acp.Server(
        written.append,
        runs_root=tmp_path / "acp-runs",
        rio_home=tmp_path / "acp-cfg",
        mcp_configs=[cfg],
    )
    try:
        server.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            ).encode()
        )
        server.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": str(project)},
                }
            ).encode()
        )
        sid = written[-1]["result"]["sessionId"]
        sess = server.sessions[sid]
        assert sess.config.mcp_configs == [cfg.resolve()]
        assert "docs" in sess.config.mcp_names
    finally:
        server.close()
