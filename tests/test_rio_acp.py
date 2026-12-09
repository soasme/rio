"""ACP v1 server: initialize, sessions, per-session MCP configs, streaming, cancel, and stdio."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import acp as acp_sdk
import pytest
from acp import schema as acp_schema

from rio import acp, mcp
from rio.acp_broker import emit_session_event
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


def test_mcp_server_emits_tool_call_and_cmd_events(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []
    server = mcp.Server(tmp_path, tmp_path / "out", on_event=events.append)
    try:
        res = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            'with open("/cmd/clone", "r+") as f:\n'
                            '    f.write("exec echo hello-cmd")\n'
                            "    n = f.read().strip()\n"
                            'print(open("/cmd/" + n + "/wait").read().strip())\n'
                        )
                    },
                },
            }
        )
        assert res is not None
        assert res["result"]["isError"] is False
    finally:
        server.close()

    starts = [e for e in events if e["sessionUpdate"] == "tool_call"]
    updates = [e for e in events if e["sessionUpdate"] == "tool_call_update"]
    assert len(starts) == 2
    assert len(updates) == 2
    assert starts[0]["title"].startswith("python:")
    assert starts[1]["title"] == "cmd: echo hello-cmd"
    by_id = {u["toolCallId"]: u for u in updates}
    for s in starts:
        u = by_id[s["toolCallId"]]
        assert u["status"] == "completed"
        assert u["content"][0]["type"] == "content"
        assert u["content"][0]["content"]["type"] == "text"


def test_broker_forwards_tool_events_only_while_prompting_and_checks_token(
    tmp_path: Path,
) -> None:
    out: list[dict[str, Any]] = []
    started = threading.Event()
    proceed = threading.Event()
    done = threading.Event()

    def runner(
        run: Run,
        spec: Launch,
        on_chunk: Callable[[str], None],
        handle: acp._ProcessHandle,
    ) -> acp.PromptResult:
        assert run.mcp_socket is not None
        assert run.mcp_socket_token is not None
        started.set()
        assert emit_session_event(
            run.mcp_socket,
            run.mcp_socket_token,
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "py-1",
                "title": "python: print(1)",
                "kind": "execute",
                "status": "in_progress",
            },
        )
        # Wrong token is rejected.
        assert not emit_session_event(
            run.mcp_socket,
            "wrong-token",
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "py-1",
                "status": "completed",
            },
        )
        # Disallowed update type is rejected.
        assert not emit_session_event(
            run.mcp_socket,
            run.mcp_socket_token,
            {
                "sessionUpdate": "agent_message_chunk",
                "toolCallId": "py-1",
            },
        )
        assert emit_session_event(
            run.mcp_socket,
            run.mcp_socket_token,
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "py-1",
                "status": "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": "1\n"}}],
            },
        )
        proceed.wait(timeout=5)
        return acp.PromptResult(returncode=0)

    def write(msg: dict[str, Any]) -> None:
        out.append(msg)
        if msg.get("id") == 3:
            done.set()

    server = acp.Server(
        write,
        runs_root=tmp_path / "runs",
        rio_home=tmp_path / "home",
        runner=runner,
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
    session = server.sessions[sid]
    assert session.broker is not None

    # Stray event while idle is accepted by broker socket but NOT forwarded as session/update.
    assert emit_session_event(
        session.broker.path,
        session.broker.token,
        {
            "sessionUpdate": "tool_call",
            "toolCallId": "stray-idle",
            "title": "stray",
            "status": "in_progress",
        },
    )
    assert not any(m.get("method") == "session/update" for m in out)

    _send(
        server,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]},
        },
    )
    assert started.wait(timeout=5)
    proceed.set()
    assert done.wait(timeout=5)

    updates = [m["params"]["update"] for m in out if m.get("method") == "session/update"]
    assert [u["sessionUpdate"] for u in updates] == ["tool_call", "tool_call_update"]
    assert updates[0]["toolCallId"] == "py-1"
    assert updates[1]["status"] == "completed"
    server.close()


def test_official_acp_sdk_conformance_tool_updates_path_fallback_and_cancel(
    tmp_path: Path,
) -> None:
    """End-to-end conformance test against the official ``agent-client-protocol`` SDK."""
    fake_home = tmp_path / "home"
    local_bin = fake_home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    work = tmp_path / "work"
    work.mkdir()

    # Fake codex installed ONLY in ~/.local/bin (not in minimal desktop PATH).
    # It spawns real ``rio mcp``, runs a Small Python call + /cmd job, and replies.
    fake_codex = local_bin / "codex"
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys, time\n"
        "argv = sys.argv[1:]\n"
        "task = argv[-1]\n"
        "if task == 'sleep':\n"
        "    print('starting', flush=True)\n"
        "    time.sleep(30)\n"
        "    sys.exit(0)\n"
        "cmd = None\n"
        "args = []\n"
        "for i, a in enumerate(argv):\n"
        "    if a == '-c' and i + 1 < len(argv):\n"
        "        val = argv[i + 1]\n"
        "        if val.startswith('mcp_servers.rio.command='):\n"
        "            cmd = json.loads(val.split('=', 1)[1])\n"
        "        elif val.startswith('mcp_servers.rio.args='):\n"
        "            args = json.loads(val.split('=', 1)[1])\n"
        "proc = subprocess.Popen(\n"
        "    [cmd, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,\n"
        "    text=True, env=os.environ,\n"
        ")\n"
        "def rpc(msg):\n"
        "    assert proc.stdin and proc.stdout\n"
        "    proc.stdin.write(json.dumps(msg) + '\\n')\n"
        "    proc.stdin.flush()\n"
        "    return json.loads(proc.stdout.readline())\n"
        "rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})\n"
        "code = (\n"
        '    \'with open("/cmd/clone", "r+") as f:\\n\'\n'
        "    '    f.write(\"exec echo sdk-cmd-ok\")\\n'\n"
        "    '    n = f.read().strip()\\n'\n"
        '    \'print("py:", 2 + 2, open("/cmd/" + n + "/data").read().strip())\\n\'\n'
        ")\n"
        "res = rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',\n"
        "           'params': {'name': 'python', 'arguments': {'code': code}}})\n"
        "proc.stdin.close()\n"
        "proc.wait(timeout=10)\n"
        "print('Final:', res['result']['content'][0]['text'].splitlines()[0], flush=True)\n",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)

    class _RecorderClient:
        def __init__(self) -> None:
            self.updates: list[Any] = []
            self.saw_chunk = asyncio.Event()

        async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
            self.updates.append((session_id, update))
            if isinstance(update, acp_schema.AgentMessageChunk):
                self.saw_chunk.set()

    async def _exercise() -> None:
        recorder = _RecorderClient()
        # Minimal desktop PATH (missing ~/.local/bin) to exercise PATH fallback.
        env = {
            "HOME": str(fake_home),
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent / "src"),
        }
        async with acp_sdk.spawn_agent_process(
            cast(acp_sdk.Client, recorder),
            sys.executable,
            "-m",
            "rio",
            "acp",
            "--agent",
            "codex",
            env=env,
            cwd=work,
        ) as (conn, _proc):
            init = await conn.initialize(protocol_version=1)
            assert init.protocol_version == 1
            assert init.agent_info is not None
            assert init.agent_info.name == "rio"

            sess = await conn.new_session(cwd=str(work))
            resp = await conn.prompt(
                session_id=sess.session_id,
                prompt=[acp_schema.TextContentBlock(text="compute")],
            )
            assert resp.stop_reason == "end_turn"

            starts = [
                u
                for sid, u in recorder.updates
                if sid == sess.session_id and isinstance(u, acp_schema.ToolCallStart)
            ]
            progresses = [
                u
                for sid, u in recorder.updates
                if sid == sess.session_id and isinstance(u, acp_schema.ToolCallProgress)
            ]
            chunks = [
                u
                for sid, u in recorder.updates
                if sid == sess.session_id and isinstance(u, acp_schema.AgentMessageChunk)
            ]
            assert len(starts) == 2
            assert any(s.title.startswith("python:") for s in starts)
            assert any(s.title == "cmd: echo sdk-cmd-ok" for s in starts)
            assert len(progresses) == 2
            assert all(p.status == "completed" for p in progresses)
            assert any(
                isinstance(c.content, acp_schema.TextContentBlock)
                and "py: 4 sdk-cmd-ok" in c.content.text
                for c in chunks
            )

            # Exercise cancellation through the official SDK.
            recorder.saw_chunk.clear()
            prompt_task = asyncio.create_task(
                conn.prompt(
                    session_id=sess.session_id,
                    prompt=[acp_schema.TextContentBlock(text="sleep")],
                )
            )
            await asyncio.wait_for(recorder.saw_chunk.wait(), timeout=10)
            await conn.cancel(session_id=sess.session_id)
            cancel_resp = await asyncio.wait_for(prompt_task, timeout=10)
            assert cancel_resp.stop_reason == "cancelled"

            # Exercise ACP v1 configOptions & set_config_option / set_session_mode via SDK.
            assert sess.config_options is not None
            by_id = {opt.id: opt for opt in sess.config_options}
            assert by_id["agent"].current_value == "codex"
            assert by_id["model"].current_value == "default"
            assert by_id["thought_level"].current_value == "default"
            # The SDK client does not advertise boolean options: on/off select fallback.
            assert by_id["snapshots"].current_value == "off"
            assert sess.modes is not None
            assert sess.modes.current_mode_id == "codex"

            set_think = await conn.set_config_option(
                config_id="thought_level", session_id=sess.session_id, value="high"
            )
            assert {o.id: o.current_value for o in set_think.config_options}["thought_level"] == (
                "high"
            )

            set_model = await conn.set_config_option(
                config_id="model", session_id=sess.session_id, value="o3"
            )
            assert {o.id: o.current_value for o in set_model.config_options}["model"] == "o3"

            # Switching mode to gemini omits thought_level and resets non-gemini model.
            await conn.set_session_mode(session_id=sess.session_id, mode_id="gemini")
            assert any(
                isinstance(u, acp_schema.CurrentModeUpdate) and u.current_mode_id == "gemini"
                for _sid, u in recorder.updates
            )
            assert any(
                isinstance(u, acp_schema.ConfigOptionUpdate)
                and not any(o.id == "thought_level" for o in u.config_options)
                for _sid, u in recorder.updates
            )

    asyncio.run(_exercise())


def test_acp_config_options_switching_validation_and_extension_flags(tmp_path: Path) -> None:
    from rio.extensions import ExtensionRuntime

    rio_home = tmp_path / "home"
    rio_home.mkdir()
    (rio_home / "config.json").write_text(
        json.dumps({"models": {"claude": ["claude-opus-custom", "sonnet"]}}),
        encoding="utf-8",
    )
    rt = ExtensionRuntime()
    rt.load_setup(
        "plan_ext",
        lambda rio: rio.register_flag(
            "plan-first", flag_type="bool", default=False, description="Plan before editing"
        ),
    )

    out: list[dict[str, Any]] = []
    seen_specs: list[tuple[Run, Launch]] = []
    done = threading.Event()

    def runner(
        run: Run,
        spec: Launch,
        on_chunk: Callable[[str], None],
        handle: acp._ProcessHandle,
    ) -> acp.PromptResult:
        seen_specs.append((run, spec))
        return acp.PromptResult(returncode=0)

    def write(msg: dict[str, Any]) -> None:
        out.append(msg)
        if msg.get("id") == 10:
            done.set()

    server = acp.Server(
        write,
        agent="claude",
        model="claude-opus-custom",
        thinking="max",
        runs_root=tmp_path / "runs",
        rio_home=rio_home,
        runner=runner,
        extension_runtime=rt,
    )
    try:
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": 1,
                    "clientCapabilities": {"session": {"configOptions": {"boolean": {}}}},
                },
            },
        )
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {
                    "cwd": str(tmp_path),
                    "configOptions": [{"configId": "ext:plan-first", "value": True}],
                },
            },
        )
        new_res = out[-1]["result"]
        sid = new_res["sessionId"]
        opts = {o["id"]: o for o in new_res["configOptions"]}
        assert opts["agent"]["currentValue"] == "claude"
        assert opts["model"]["currentValue"] == "claude-opus-custom"
        assert opts["thought_level"]["currentValue"] == "max"
        assert opts["ext:plan-first"]["currentValue"] is True

        # Switch to codex: 'max' is invalid on codex so thinking resets to 'default'.
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/set_config_option",
                "params": {"sessionId": sid, "configId": "agent", "value": "codex"},
            },
        )
        opts2 = {o["id"]: o for o in out[-1]["result"]["configOptions"]}
        assert opts2["agent"]["currentValue"] == "codex"
        assert opts2["model"]["currentValue"] == "default"
        assert opts2["thought_level"]["currentValue"] == "default"

        # Invalid thinking level for codex ('max') is rejected with -32602.
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/set_config_option",
                "params": {"sessionId": sid, "configId": "thought_level", "value": "max"},
            },
        )
        assert out[-1]["error"]["code"] == -32602

        # Set valid codex model + xhigh thinking + snapshots.
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "session/set_config_option",
                "params": {"sessionId": sid, "configId": "model", "value": "gpt-5.4"},
            },
        )
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "session/set_config_option",
                "params": {"sessionId": sid, "configId": "thought_level", "value": "xhigh"},
            },
        )
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "session/set_config_option",
                "params": {"sessionId": sid, "configId": "snapshots", "value": True},
            },
        )

        # Prompt uses updated codex agent, gpt-5.4 model, xhigh thinking, and ext flag.
        _send(
            server,
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]},
            },
        )
        assert done.wait(timeout=5)
        ran, spec = seen_specs[0]
        assert spec.argv[:2] == ["codex", "exec"]
        assert ran.model == "gpt-5.4"
        assert ran.thinking == "xhigh"
        assert ran.extension_flags == {"plan-first": True}
        assert 'model_reasoning_effort="xhigh"' in spec.argv
    finally:
        server.close()


def test_session_close_eviction_and_boolean_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acp, "MAX_SESSIONS", 2)
    out: list[dict[str, Any]] = []
    server = acp.Server(out.append, runs_root=tmp_path / "runs", rio_home=tmp_path / "home")
    try:
        _send(
            server,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        )
        caps = out[-1]["result"]["agentCapabilities"]
        assert caps["sessionCapabilities"] == {"close": {}}

        sids = []
        for rid in (2, 3, 4):  # the third session evicts the least recently used idle one
            _send(
                server,
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": "session/new",
                    "params": {"cwd": str(tmp_path)},
                },
            )
            sids.append(out[-1]["result"]["sessionId"])
        assert sorted(server.sessions) == sorted(sids[1:])

        opts = {o["id"]: o for o in out[-1]["result"]["configOptions"]}
        assert opts["snapshots"]["type"] == "select"
        set_on = {"sessionId": sids[2], "configId": "snapshots", "value": "on"}
        _send(
            server,
            {"jsonrpc": "2.0", "id": 5, "method": "session/set_config_option", "params": set_on},
        )
        updated = {o["id"]: o for o in out[-1]["result"]["configOptions"]}
        assert updated["snapshots"]["currentValue"] == "on"

        for rid in (6, 7):  # closing is idempotent
            _send(
                server,
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "method": "session/close",
                    "params": {"sessionId": sids[1]},
                },
            )
            assert out[-1] == {"jsonrpc": "2.0", "id": rid, "result": {}}
        assert list(server.sessions) == [sids[2]]
    finally:
        server.close()
