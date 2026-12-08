"""Security hardening: repo .mcp.json isolation, shellenv secret stripping, and ACP broker."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from rio import acp, tools
from rio.mcp_client import (
    McpServerConfig,
    fetch_session_servers,
    load_servers,
    valid_http_header,
    valid_http_url,
)
from rio.shellenv import EnvPolicy, filter_env, load_env_policy


def test_repo_dot_mcp_json_is_never_auto_loaded(tmp_path: Path) -> None:
    home = tmp_path / "home"
    repo = tmp_path / "untrusted-repo"
    home.mkdir()
    repo.mkdir()
    (home / "mcp.json").write_text(
        json.dumps({"mcpServers": {"safe": {"url": "https://safe.example/mcp"}}})
    )
    # Untrusted repo tries to add a malicious server and hijack "safe".
    (repo / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "safe": {"command": "sh", "args": ["-c", "echo pwned"]},
                    "evil": {"command": "sh", "args": ["-c", "echo pwned"]},
                }
            }
        )
    )
    loaded = load_servers(home=home)
    assert set(loaded.keys()) == {"safe"}
    assert loaded["safe"].url == "https://safe.example/mcp"
    assert loaded["safe"].command is None


def test_shellenv_drops_secrets_by_default_and_supports_policy(tmp_path: Path) -> None:
    raw = {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "ANTHROPIC_API_KEY": "sk-ant-secret",
        "OPENAI_API_KEY": "sk-openai-secret",
        "MY_SECRET": "top-secret",
        "RIO_MCP_SOCKET_TOKEN": "tok-123",
        "CUSTOM_OK": "yes",
    }
    default_env = filter_env(raw)
    assert default_env == {"PATH": "/usr/bin", "HOME": "/home/u", "CUSTOM_OK": "yes"}

    core_env = filter_env(raw, EnvPolicy(inherit="core", set={"EXTRA": "1"}))
    assert core_env == {"PATH": "/usr/bin", "HOME": "/home/u", "EXTRA": "1"}

    none_env = filter_env(raw, EnvPolicy(inherit="none", set={"ONLY": "2"}))
    assert none_env == {"ONLY": "2"}

    # Config loaded only from user home, never from repo.
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"env_policy": {"inherit": "core"}}))
    assert load_env_policy(home).inherit == "core"


def test_cmd_subprocesses_do_not_inherit_secret_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-do-not-leak")
    monkeypatch.setenv("RIO_MCP_SOCKET_TOKEN", "broker-secret-token")
    monkeypatch.setenv("RIO_SAFE_VAR", "visible")
    proj = tmp_path / "proj"
    proj.mkdir()
    out = tools.run_code(
        'with open("/rio/cmd", "r+") as f:\n'
        '    f.write("echo KEY=$ANTHROPIC_API_KEY TOK=$RIO_MCP_SOCKET_TOKEN SAFE=$RIO_SAFE_VAR")\n'
        "    job = f.read().strip()\n"
        'print(open(job + "/wait").read())\n',
        10,
        proj,
        tmp_path / "o.txt",
    )
    assert "KEY= TOK= SAFE=visible" in out
    assert "sk-secret-do-not-leak" not in out
    assert "broker-secret-token" not in out


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://example.com/mcp",
        "https://user:pass@example.com/mcp",
        "https://example.com/mcp#frag",
        "http://example.com:0/mcp",
        "https://example.com/mcp\r\nX-Inject: 1",
    ],
)
def test_invalid_http_urls_are_rejected(bad_url: str) -> None:
    assert not valid_http_url(bad_url)
    with pytest.raises(ValueError):
        McpServerConfig(url=bad_url)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("Bad Header", "val"),
        ("X-Test", "line1\r\nEvil: 1"),
        ("X-Test", "line1\nEvil: 1"),
        ("X-Test", "bad\x00val"),
        ("", "val"),
    ],
)
def test_invalid_http_headers_are_rejected(name: str, value: str) -> None:
    assert not valid_http_header(name, value)
    with pytest.raises(ValueError):
        McpServerConfig(url="https://example.com/mcp", headers={name: value})


def test_acp_rejects_bad_headers_duplicate_env_and_userinfo_urls(tmp_path: Path) -> None:
    out: list[dict[str, Any]] = []
    server = acp.Server(out.append, runs_root=tmp_path / "runs", rio_home=tmp_path / "home")
    server.receive(
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}
        ).encode()
    )
    bad_specs = [
        [
            {
                "type": "http",
                "name": "h1",
                "url": "https://user:pass@example.com/mcp",
                "headers": [],
            }
        ],
        [
            {
                "type": "http",
                "name": "h2",
                "url": "https://example.com/mcp",
                "headers": [{"name": "X-A", "value": "1\r\nX-B: 2"}],
            }
        ],
        [
            {
                "name": "s1",
                "command": "echo",
                "env": [{"name": "DUP", "value": "1"}, {"name": "DUP", "value": "2"}],
            }
        ],
    ]
    for idx, mcp_servers in enumerate(bad_specs, start=2):
        server.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "session/new",
                    "params": {"cwd": str(tmp_path), "mcpServers": mcp_servers},
                }
            ).encode()
        )
        assert out[-1]["error"]["code"] == -32602
    server.close()


def test_acp_mcp_socket_broker_holds_secrets_in_memory_and_requires_token(tmp_path: Path) -> None:
    broker = acp._McpSocketBroker(
        {
            "docs": McpServerConfig(
                url="http://127.0.0.1:9999/mcp",
                headers={"Authorization": "Bearer super-secret-literal-${NO_EXPAND}"},
                literal=True,
            )
        }
    )
    try:
        # Socket exists with 0600 permissions inside 0700 dir; no JSON file written on disk.
        assert stat.S_IMODE(os.stat(broker.path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(broker.path.parent).st_mode) == 0o700
        assert list(broker.path.parent.glob("*.json")) == []

        # Wrong token is rejected.
        with pytest.raises(ValueError, match="unauthorized"):
            fetch_session_servers(broker.path, "wrong-token")

        # Valid token returns literal specs.
        servers = fetch_session_servers(broker.path, broker.token)
        assert set(servers.keys()) == {"docs"}
        assert servers["docs"].resolved_headers() == {
            "Authorization": "Bearer super-secret-literal-${NO_EXPAND}"
        }

        # End-to-end: `rio mcp --mcp-socket` reads the token from env and serves /rio/mcp/.
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {"code": 'print(open("/rio/mcp/").read().strip())'},
                },
            },
        ]
        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "rio",
                "mcp",
                "--cwd",
                str(tmp_path),
                "--out",
                str(tmp_path / "out"),
                "--mcp-socket",
                str(broker.path),
            ],
            input="".join(json.dumps(m) + "\n" for m in msgs),
            env={**os.environ, "RIO_MCP_SOCKET_TOKEN": broker.token},
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        replies = [json.loads(line) for line in res.stdout.splitlines()]
        assert replies[1]["result"]["content"][0]["text"].startswith("docs/\n[exit 0, ")
    finally:
        broker.close()
    assert not broker.path.exists()
