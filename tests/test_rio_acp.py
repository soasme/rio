"""ACP v1 server: initialize, sessions, per-session MCP configs, streaming, cancel, and stdio."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rio import acp
from rio.agents import Launch, Run


def _send(server: acp.Server, msg: dict[str, Any]) -> None:
    server.receive(json.dumps(msg).encode("utf-8"))


def test_initialize_session_prompt_and_streaming(tmp_path: Path) -> None:
    out: list[dict[str, Any]] = []
    done = threading.Event()
    seen_runs: list[Run] = []

    def fake_runner(
        run: Run,
        spec: Launch,
        on_chunk: Callable[[str], None],
        handle: acp._ProcessHandle,
    ) -> acp.PromptResult:
        seen_runs.append(run)
        on_chunk("hello ")
        on_chunk("world")
        return acp.PromptResult(returncode=0)

    def write(msg: dict[str, Any]) -> None:
        out.append(msg)
        if msg.get("id") == 3:
            done.set()

    server = acp.Server(
        write,
        agent="codex",
        model="gpt-test",
        runs_root=tmp_path / "runs",
        rio_home=tmp_path / "home",
        runner=fake_runner,
    )
    # Session call before initialize is rejected.
    _send(
        server,
        {"jsonrpc": "2.0", "id": 0, "method": "session/new", "params": {"cwd": str(tmp_path)}},
    )
    assert out[-1]["error"]["code"] == -32002

    _send(
        server,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
    )
    init = out[-1]["result"]
    assert init["protocolVersion"] == 1
    assert init["agentCapabilities"]["mcpCapabilities"] == {"http": True, "sse": False}
    assert init["agentInfo"]["name"] == "rio"

    # Duplicate initialize is rejected.
    _send(
        server,
        {"jsonrpc": "2.0", "id": 99, "method": "initialize", "params": {"protocolVersion": 1}},
    )
    assert out[-1]["error"]["code"] == -32600

    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/new",
            "params": {
                "cwd": str(tmp_path),
                "mcpServers": [
                    {
                        "type": "http",
                        "name": "docs",
                        "url": "http://127.0.0.1:8765/mcp",
                        "headers": [{"name": "Authorization", "value": "Bearer tok"}],
                    }
                ],
            },
        },
    )
    sid = out[-1]["result"]["sessionId"]
    # Zero session MCP credential files written to disk; served over private Unix socket.
    assert not (tmp_path / "runs" / sid / "acp-mcp.json").exists()
    session_obj = server.sessions[sid]
    assert session_obj.broker is not None
    sock_path = session_obj.broker.path
    assert sock_path.exists()
    assert (os.stat(sock_path).st_mode & 0o777) == 0o600

    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "say hi"}]},
        },
    )
    assert done.wait(timeout=5)
    updates = [m["params"]["update"] for m in out if m.get("method") == "session/update"]
    assert [u["content"]["text"] for u in updates] == ["hello ", "world"]
    reply = next(m for m in out if m.get("id") == 3)
    assert reply["result"] == {"stopReason": "end_turn"}
    assert seen_runs[0].mcp_socket == sock_path
    assert seen_runs[0].mcp_socket_token == session_obj.broker.token
    assert seen_runs[0].mcp_servers == ["docs"]

    server.close()
    assert not sock_path.exists()


def test_cancel_concurrent_prompt_and_duplicate_id(tmp_path: Path) -> None:
    out: list[dict[str, Any]] = []
    started = threading.Event()
    finished = threading.Event()

    def blocking_runner(
        run: Run,
        spec: Launch,
        on_chunk: Callable[[str], None],
        handle: acp._ProcessHandle,
    ) -> acp.PromptResult:
        started.set()
        while not handle.cancelled:
            threading.Event().wait(0.01)
        return acp.PromptResult(returncode=-9, cancelled=True)

    def write(msg: dict[str, Any]) -> None:
        out.append(msg)
        if msg.get("id") == 10:
            finished.set()

    server = acp.Server(
        write,
        runs_root=tmp_path / "runs",
        rio_home=tmp_path / "home",
        runner=blocking_runner,
    )
    _send(
        server,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
    )
    _send(
        server,
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}},
    )
    sid = out[-1]["result"]["sessionId"]

    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "wait"}]},
        },
    )
    assert started.wait(timeout=5)

    # Duplicate outstanding request id is rejected.
    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "session/new",
            "params": {"cwd": str(tmp_path)},
        },
    )
    assert out[-1]["error"]["code"] == -32600

    # Concurrent prompt in the same session is rejected.
    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "second"}]},
        },
    )
    assert out[-1]["error"]["code"] == -32000

    # Cancel notification finishes the active prompt with stopReason=cancelled.
    _send(server, {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
    assert finished.wait(timeout=5)
    reply = next(m for m in out if m.get("id") == 10)
    assert reply["result"] == {"stopReason": "cancelled"}
    server.close()


def test_session_mcp_rejects_duplicates_and_collisions(tmp_path: Path) -> None:
    out: list[dict[str, Any]] = []
    home = tmp_path / "home"
    home.mkdir()
    (home / "mcp.json").write_text(json.dumps({"mcpServers": {"global_srv": {"command": "true"}}}))
    server = acp.Server(out.append, runs_root=tmp_path / "runs", rio_home=home)
    _send(
        server,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
    )

    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/new",
            "params": {
                "cwd": str(tmp_path),
                "mcpServers": [{"name": "global_srv", "command": "echo"}],
            },
        },
    )
    assert out[-1]["error"]["code"] == -32602

    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/new",
            "params": {
                "cwd": str(tmp_path),
                "mcpServers": [
                    {"name": "dup", "command": "echo"},
                    {"name": "dup", "command": "echo"},
                ],
            },
        },
    )
    assert out[-1]["error"]["code"] == -32602
    server.close()


def test_rio_acp_subprocess_stdio(tmp_path: Path) -> None:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path)}},
    ]
    result = subprocess.run(
        [sys.executable, "-m", "rio", "acp", "--agent", "codex"],
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert replies[0]["id"] == 1
    assert replies[0]["result"]["protocolVersion"] == 1
    assert replies[1]["id"] == 2
    assert isinstance(replies[1]["result"]["sessionId"], str)
