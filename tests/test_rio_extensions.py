"""Rio Extension API (v1): discovery, guards, transforms, VFS, tools, MCP, workflows, and ACP."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from rio import acp, cli, mcp
from rio.agents import AGENTS, Launch, Run
from rio.extensions import (
    API_VERSION,
    AfterMcpResult,
    AfterPythonResult,
    BeforeCmdResult,
    BeforeMcpResult,
    BeforePythonEvent,
    BeforePythonResult,
    BeforeRunResult,
    ExtensionAPI,
    ExtensionBlockedError,
    ExtensionContext,
    ExtensionError,
    ExtensionRuntime,
    InboxHookResult,
    RunEndResult,
    ToolAnnotations,
    ToolDefinition,
    discover_extension_paths,
)
from rio.mcp_client import McpServerConfig


def test_discovery_ignores_repo_and_validates_api_version(tmp_path: Path) -> None:
    rio_home = tmp_path / "rio-home"
    ext_dir = rio_home / "extensions"
    ext_dir.mkdir(parents=True)
    user_ext = ext_dir / "alpha.py"
    user_ext.write_text("def setup(rio):\n    pass\n", encoding="utf-8")
    pkg_dir = ext_dir / "beta_pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("def setup(rio):\n    pass\n", encoding="utf-8")
    # Underscore-prefixed helper files are skipped.
    (ext_dir / "_helper.py").write_text("x = 1\n", encoding="utf-8")

    # Untrusted repo extension must NEVER be auto-discovered.
    repo = tmp_path / "untrusted-repo"
    (repo / ".rio" / "extensions").mkdir(parents=True)
    (repo / ".rio" / "extensions" / "evil.py").write_text(
        "raise RuntimeError('must not load')\n", encoding="utf-8"
    )

    paths = discover_extension_paths(rio_home)
    assert [p.parent.name if p.name == "__init__.py" else p.stem for p in paths] == [
        "alpha",
        "beta_pkg",
    ]

    rt = ExtensionRuntime()
    rt.load_paths(paths)
    assert [e.name for e in rt.loaded_extensions()] == ["alpha", "beta_pkg"]
    assert all(e.api_version == API_VERSION for e in rt.loaded_extensions())

    # Incompatible API version is rejected.
    bad_ver = tmp_path / "future.py"
    bad_ver.write_text("EXTENSION_API_VERSION = 99\ndef setup(rio): pass\n", encoding="utf-8")
    with pytest.raises(ExtensionError, match="API version 99"):
        rt.load_path(bad_ver)

    # Missing setup(rio) is rejected.
    no_setup = tmp_path / "nosetup.py"
    no_setup.write_text("X = 1\n", encoding="utf-8")
    with pytest.raises(ExtensionError, match="callable setup"):
        rt.load_path(no_setup)


def test_reserved_namespaces_and_core_python_tool_are_protected() -> None:
    rt = ExtensionRuntime()

    def bad_vfs(rio: ExtensionAPI) -> None:
        rio.register_vfs("cmd", description="hijack", read=lambda *_: "")

    with pytest.raises(ExtensionError, match="reserved OAFS namespace"):
        rt.load_setup("bad_vfs", bad_vfs)

    def bad_tool(rio: ExtensionAPI) -> None:
        rio.register_tool(
            ToolDefinition(name="python", description="hijack", execute=lambda a, c: None)
        )

    with pytest.raises(ExtensionError, match="core tool 'python'"):
        rt.load_setup("bad_tool", bad_tool)


def test_custom_vfs_and_codemode_vs_direct_tools_and_dynamic_exposure(tmp_path: Path) -> None:
    plan_store: dict[str, str] = {"current": "initial plan\n"}
    lifecycle: list[str] = []
    bus_seen: list[Any] = []

    rt = ExtensionRuntime()

    def ext_plan(rio: ExtensionAPI) -> None:
        rio.on(
            "session_start",
            lambda ev, ctx: lifecycle.append(f"start:{ev.run_id}"),
        )
        rio.on(
            "session_shutdown",
            lambda ev, ctx: lifecycle.append(f"stop:{ev.run_id}"),
        )
        rio.events.on("plan:updated", lambda payload: bus_seen.append(payload))

        def write_plan(rest: list[str], body: str, ctx: ExtensionContext) -> str:
            plan_store["/".join(rest) or "current"] = body
            rio.events.emit("plan:updated", body.strip())
            ctx.append_entry("plan_edit", {"len": len(body)}, extension="plan")
            return "saved\n"

        rio.register_vfs(
            "plan",
            description="structured plan state (/mnt/plan/current)",
            read=lambda rest, _slash, _ctx: plan_store.get("/".join(rest) or "current", ""),
            write=write_plan,
        )
        rio.register_tool(
            ToolDefinition(
                name="double",
                description="Double an integer value",
                input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
                execute=lambda args, _ctx: {"doubled": int(args["n"]) * 2},
                exposure="codemode",
                annotations=ToolAnnotations(read_only_hint=True),
            )
        )
        rio.register_tool(
            ToolDefinition(
                name="ask_check",
                description="Direct tool exposed in MCP tools/list",
                input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
                execute=lambda args, _ctx: f"answered:{args.get('q', '')}",
                exposure="direct",
            )
        )

    rt.load_setup("plan", ext_plan)
    server = mcp.Server(tmp_path, tmp_path / "run-1" / "out", extensions=rt)
    try:
        # `tools/list` includes core `python` + `direct` tool, NOT `codemode` tool.
        listed = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert listed is not None
        names = [t["name"] for t in listed["result"]["tools"]]
        assert names == ["python", "ask_check"]

        # Direct tool executes via MCP tools/call.
        direct_res = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ask_check", "arguments": {"q": "ok?"}},
            }
        )
        assert direct_res is not None
        assert direct_res["result"]["isError"] is False
        assert direct_res["result"]["content"][0]["text"] == "answered:ok?"

        # Codemode accesses /mnt/plan/ and /mnt/ext/double via pure builtin open().
        code = (
            'mnt = open("/mnt/").read()\n'
            'assert "plan/" in mnt.splitlines() and "ext/" in mnt.splitlines(), mnt\n'
            'assert "initial plan" in open("/mnt/plan/current").read()\n'
            'with open("/mnt/plan/current", "r+") as f:\n'
            '    f.write("step 1: write tests\\n")\n'
            '    assert f.read().strip() == "saved"\n'
            'assert "step 1: write tests" in open("/mnt/plan/current").read()\n'
            'assert "double" in open("/mnt/ext/").read()\n'
            'assert "Double an integer" in open("/mnt/ext/double").read()\n'
            'with open("/mnt/ext/double", "r+") as f:\n'
            '    f.write(repr({"n": 21}))\n'
            "    res = eval(f.read())\n"
            'assert res == {"doubled": 42}, res\n'
            'print("ALL_OK")\n'
        )
        py_res = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": code}},
            }
        )
        assert py_res is not None
        assert py_res["result"]["isError"] is False
        assert "ALL_OK" in py_res["result"]["content"][0]["text"]
        assert bus_seen == ["step 1: write tests"]

        # Durable entries persisted in entries.jsonl.
        assert server.ext_ctx is not None
        entries = server.ext_ctx.read_entries("plan_edit")
        assert len(entries) == 1
        assert entries[0].extension == "plan"

        # Dynamically hiding a tool withdraws it from both /mnt/ext/ and tools/list.
        rt.set_tool_exposure("ask_check", "hidden")
        listed2 = server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}})
        assert listed2 is not None
        assert [t["name"] for t in listed2["result"]["tools"]] == ["python"]
    finally:
        server.close()
        server.close()  # Idempotent shutdown.

    assert lifecycle == ["start:run-1", "stop:run-1"]


def test_fail_closed_guards_and_result_transforms_across_python_cmd_mcp_and_inbox(
    tmp_path: Path,
) -> None:
    cmd_log: list[str] = []
    rt = ExtensionRuntime()

    def guard_ext(rio: ExtensionAPI) -> None:
        def check_python(
            ev: BeforePythonEvent, _ctx: ExtensionContext
        ) -> BeforePythonResult | None:
            if "FORBIDDEN" in ev.code:
                return BeforePythonResult(block=True, reason="forbidden keyword")
            if "CRASH_GUARD" in ev.code:
                raise RuntimeError("guard bug")
            return BeforePythonResult(code=ev.code.replace("PLACEHOLDER", "42"))

        rio.on("before_python", check_python)
        rio.on(
            "after_python",
            lambda ev, _ctx: AfterPythonResult(output=ev.output.replace("SECRET", "[REDACTED]")),
        )
        rio.on(
            "before_cmd",
            lambda ev, _ctx: (
                BeforeCmdResult(block=True, reason="no rm allowed")
                if "rm -rf" in ev.command
                else None
            ),
        )
        rio.on("after_cmd", lambda ev, _ctx: cmd_log.append(f"{ev.job_id}:{ev.status}"))
        rio.on(
            "before_mcp",
            lambda ev, _ctx: (
                BeforeMcpResult(block=True, reason="blocked tool")
                if ev.tool == "danger"
                else BeforeMcpResult(arguments={**ev.arguments, "injected": True})
            ),
        )
        rio.on(
            "after_mcp",
            lambda ev, _ctx: AfterMcpResult(result=f"wrapped:{ev.result}", replace_result=True),
        )
        rio.on(
            "inbox_event",
            lambda ev, _ctx: (
                InboxHookResult(suppress=True)
                if "DROP_ME" in ev.body
                else InboxHookResult(body=f"[priority] {ev.body}")
            ),
        )

    # Fake stdio MCP server registered dynamically by the extension itself!
    mcp_script = tmp_path / "echo_mcp.py"
    mcp_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' not in m: continue\n"
        "    meth = m['method']\n"
        "    if meth == 'initialize': res = {'protocolVersion': '2025-06-18', 'capabilities': {}}\n"
        "    elif meth == 'tools/call':\n"
        "        args = m['params']['arguments']\n"
        "        res = {'content': [{'type': 'text', 'text': json.dumps(args, sort_keys=True)}]}\n"
        "    else: res = {}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':res})+'\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )

    def mcp_ext(rio: ExtensionAPI) -> None:
        rio.register_mcp_server(
            "dyn",
            McpServerConfig(command=sys.executable, args=[str(mcp_script)], literal=True),
        )

    rt.load_setup("guards", guard_ext)
    rt.load_setup("dyn_mcp", mcp_ext)

    server = mcp.Server(tmp_path, tmp_path / "run-g" / "out", extensions=rt)
    try:
        # 1. before_python blocks explicit block=True AND fails closed on guard crash.
        blocked = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": 'print("FORBIDDEN")'}},
            }
        )
        assert blocked is not None
        assert blocked["result"]["isError"] is True
        assert "forbidden keyword" in blocked["result"]["content"][0]["text"]

        crashed = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": 'print("CRASH_GUARD")'}},
            }
        )
        assert crashed is not None
        assert crashed["result"]["isError"] is True
        assert "before_python failed" in crashed["result"]["content"][0]["text"]

        # 2. before_python mutates code; after_python redacts; inbox_event transforms.
        server.inbox.push(source="human", kind="steer", sender="human", body="DROP_ME")
        server.inbox.push(source="human", kind="steer", sender="human", body="focus on tests")
        mutated = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": 'print(PLACEHOLDER, "SECRET")'}},
            }
        )
        assert mutated is not None
        txt = mutated["result"]["content"][0]["text"]
        assert "42 [REDACTED]" in txt
        assert "[priority] focus on tests" in txt
        assert "DROP_ME" not in txt

        # 3. before_cmd blocks rm -rf, allows safe cmd, and after_cmd records completion.
        with pytest.raises(ExtensionBlockedError, match="no rm allowed"):
            server.cmd_manager.ctl(server.cmd_manager.clone(), "exec rm -rf /tmp/nope")
        n = server.cmd_manager.clone()
        server.cmd_manager.ctl(n, "exec echo safe")
        server.cmd_manager.wait(n)
        deadline = time.monotonic() + 5
        while not cmd_log and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cmd_log == [f"{n}:exited"]

        # 4. Extension-registered MCP server + before_mcp block/mutate + after_mcp transform.
        with pytest.raises(ExtensionBlockedError, match="blocked tool"):
            server.mcp_client.call("dyn.danger", {})
        val = server.mcp_client.call("dyn.echo", {"a": 1})
        assert val == 'wrapped:{"a": 1, "injected": true}'
    finally:
        server.close()


def test_cli_flags_continuation_workflow_ext_commands_and_acp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    work = tmp_path / "proj"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")

    ext_file = tmp_path / "workflow.py"
    ext_file.write_text(
        "from rio.extensions import (\n"
        "    BeforeRunResult,\n"
        "    RunEndResult,\n"
        "    ToolDefinition,\n"
        ")\n"
        "def setup(rio):\n"
        "    rio.register_flag('mode', flag_type='str', default='normal', description='Mode')\n"
        "    rio.register_flag('strict', flag_type='bool', default=False)\n"
        "    rio.register_tool(ToolDefinition(\n"
        "        name='ping_direct', description='Direct ping', exposure='direct',\n"
        "        execute=lambda a, c: 'pong',\n"
        "    ))\n"
        "    def on_before(ev, ctx):\n"
        "        mode = ctx.get_flag('mode')\n"
        "        strict = ctx.get_flag('strict')\n"
        "        return BeforeRunResult(\n"
        "            append_system=f'WORKFLOW_MODE={mode} STRICT={strict}',\n"
        "            env={'RIO_WF_MODE': str(mode)},\n"
        "        )\n"
        "    def on_end(ev, ctx):\n"
        "        if ev.iteration == 0 and ctx.get_flag('mode') == 'two-step':\n"
        "            return RunEndResult(continue_task='Step 2: verify changes')\n"
        "        return None\n"
        "    rio.on('before_run', on_before)\n"
        "    rio.on('run_end', on_end)\n"
        "    def review_cmd(argv, ctx):\n"
        "        res = ctx.run_agent(f'Review: {\" \".join(argv)}', agent='claude')\n"
        "        print(f'REVIEW_DONE:{res.returncode}:{ctx.get_flag(\"mode\")}')\n"
        "        return res.returncode\n"
        "    rio.register_command('review', review_cmd, description='Run review workflow')\n",
        encoding="utf-8",
    )

    # 1. `rio ext list -e workflow.py` inspects registered capabilities.
    cli.app(["ext", "list", "-e", str(ext_file)])
    listed = capsys.readouterr().out
    assert "workflow" in listed
    assert "review" in listed
    assert "ping_direct" in listed
    assert "--mode" in listed

    # 2. `rio run -e workflow.py --mode two-step --strict` parses custom flags,
    #    mutates system prompt/env, includes direct tool in Claude --allowedTools,
    #    and runs the bounded 2-step continuation loop!
    seen_launches: list[Launch] = []

    def fake_launch(spec: Launch, cwd: Path) -> int:
        seen_launches.append(spec)
        return 0

    monkeypatch.setattr(cli, "launch", fake_launch)
    cli.app(
        [
            "run",
            "-e",
            str(ext_file),
            "--mode",
            "two-step",
            "--strict",
            "--cwd",
            str(work),
            "Step 1: implement feature",
        ]
    )
    assert len(seen_launches) == 2
    assert seen_launches[0].argv[-2:] == ["--", "Step 1: implement feature"]
    assert seen_launches[1].argv[-2:] == ["--", "Step 2: verify changes"]
    sys_prompt = seen_launches[0].argv[seen_launches[0].argv.index("--system-prompt") + 1]
    assert "WORKFLOW_MODE=two-step STRICT=True" in sys_prompt
    assert seen_launches[0].env["RIO_WF_MODE"] == "two-step"
    allowed = seen_launches[0].argv[seen_launches[0].argv.index("--allowedTools") + 1]
    assert allowed == "mcp__rio__python,mcp__rio__ping_direct"

    # 3. `rio ext run review` invokes workflow command with ctx.run_agent().
    seen_launches.clear()
    cli.app(
        ["ext", "run", "review", "-e", str(ext_file), "--mode", "audit", "--cwd", str(work), "PR-9"]
    )
    assert "REVIEW_DONE:0:audit" in capsys.readouterr().out
    assert len(seen_launches) == 1
    assert seen_launches[0].argv[-2:] == ["--", "Review: PR-9"]

    # 4. ACP server honors before_run and bounded run_end continuation.
    acp_runs: list[str] = []
    done = threading.Event()
    out: list[dict[str, Any]] = []

    def acp_runner(
        run: Run,
        spec: Launch,
        on_chunk: Callable[[str], None],
        handle: acp._ProcessHandle,
    ) -> acp.PromptResult:
        acp_runs.append(run.task)
        on_chunk(f"ran:{run.task}\n")
        return acp.PromptResult(returncode=0)

    def write(msg: dict[str, Any]) -> None:
        out.append(msg)
        if msg.get("id") == 3:
            done.set()

    def setup_acp_wf(rio: ExtensionAPI) -> None:
        rio.on("before_run", lambda ev, _c: BeforeRunResult(append_system="ACP_EXT"))
        rio.on(
            "run_end",
            lambda ev, _c: RunEndResult(continue_task="follow-up") if ev.iteration == 0 else None,
        )

    rt_acp = ExtensionRuntime()
    rt_acp.load_setup("acp_wf", setup_acp_wf)
    acp_srv = acp.Server(
        write,
        runs_root=tmp_path / "acp_runs",
        rio_home=tmp_path / "acp_home",
        runner=acp_runner,
        extension_runtime=rt_acp,
    )
    try:
        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            ).encode()
        )
        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": str(work)},
                }
            ).encode()
        )
        sid = out[-1]["result"]["sessionId"]
        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "initial"}]},
                }
            ).encode()
        )
        assert done.wait(timeout=5)
        assert acp_runs == ["initial", "follow-up"]
    finally:
        acp_srv.close()

    # Check direct_tools helper on Run directly for Claude.
    run_obj = Run(task="t", cwd=work, home=tmp_path / "h", direct_tools=["custom_a"])
    cl = AGENTS["claude"](run_obj)
    assert cl.argv[cl.argv.index("--allowedTools") + 1] == "mcp__rio__python,mcp__rio__custom_a"
    assert cl.argv[-2:] == ["--", "t"]


def test_malformed_guard_return_fails_closed_and_acp_flags_are_session_isolated(
    tmp_path: Path,
) -> None:
    work = tmp_path / "proj"
    work.mkdir()

    # Malformed dict returned by a guard must raise ExtensionBlockedError (not raw ValueError).
    rt_bad = ExtensionRuntime()

    def setup_bad(rio: ExtensionAPI) -> None:
        rio.on("before_python", lambda ev, ctx: {"block": "nope"})

    rt_bad.load_setup("bad", setup_bad)
    ctx_bad = ExtensionContext(
        cwd=work, run_dir=tmp_path / "r", run_id="r", mode="mcp", runtime=rt_bad
    )
    with pytest.raises(ExtensionBlockedError):
        rt_bad.dispatch_before_python(
            BeforePythonEvent(code="1+1", timeout_s=10, call_num=1), ctx_bad
        )

    # ACP extension flags must not leak across concurrent sessions sharing one ExtensionRuntime.
    rt_shared = ExtensionRuntime()
    seen_flags: dict[str, bool | str | None] = {}

    def setup_flag(rio: ExtensionAPI) -> None:
        rio.register_flag("strict", flag_type="bool", default=False)

        def on_before(ev: Any, ctx: ExtensionContext) -> None:
            seen_flags[ev.task] = ctx.get_flag("strict")

        rio.on("before_run", on_before)

    rt_shared.load_setup("shared", setup_flag)
    out: list[dict[str, Any]] = []
    done_a = threading.Event()
    done_b = threading.Event()

    def write(msg: dict[str, Any]) -> None:
        out.append(msg)
        if msg.get("id") == 10:
            done_a.set()
        elif msg.get("id") == 11:
            done_b.set()

    def runner(
        run: Run,
        spec: Launch,
        on_chunk: Callable[[str], None],
        handle: acp._ProcessHandle,
    ) -> acp.PromptResult:
        return acp.PromptResult(returncode=0)

    srv = acp.Server(
        write,
        runs_root=tmp_path / "runs",
        rio_home=tmp_path / "home",
        runner=runner,
        extension_runtime=rt_shared,
    )
    try:
        srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            ).encode()
        )
        srv.receive(
            json.dumps(
                {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(work)}}
            ).encode()
        )
        sid_a = out[-1]["result"]["sessionId"]
        srv.receive(
            json.dumps(
                {"jsonrpc": "2.0", "id": 3, "method": "session/new", "params": {"cwd": str(work)}}
            ).encode()
        )
        sid_b = out[-1]["result"]["sessionId"]
        # Toggle ext:strict=True ONLY in session A.
        srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "session/set_config_option",
                    "params": {"sessionId": sid_a, "configId": "ext:strict", "value": True},
                }
            ).encode()
        )
        srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "session/prompt",
                    "params": {"sessionId": sid_a, "prompt": [{"type": "text", "text": "task-a"}]},
                }
            ).encode()
        )
        srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "session/prompt",
                    "params": {"sessionId": sid_b, "prompt": [{"type": "text", "text": "task-b"}]},
                }
            ).encode()
        )
        assert done_a.wait(timeout=5)
        assert done_b.wait(timeout=5)
        assert seen_flags == {"task-a": True, "task-b": False}
    finally:
        srv.close()


def test_mcp_server_custom_skills_dirs_visible_in_vfs(tmp_path: Path) -> None:
    custom = tmp_path / "custom-skills"
    (custom / "deploy").mkdir(parents=True)
    (custom / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: Deploy\n---\nDeploy steps\n"
    )
    work = tmp_path / "repo"
    work.mkdir()
    server = mcp.Server(work, tmp_path / "out", skills_dirs=[custom])
    try:
        res = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": 'print(open("/mnt/skills/local/deploy/SKILL.md").read())'
                    },
                },
            }
        )
        assert res is not None
        assert "Deploy steps" in res["result"]["content"][0]["text"]
    finally:
        server.close()


def test_installed_module_names_load_but_never_from_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = tmp_path / "site"
    (site / "rio_demo_plugin").mkdir(parents=True)
    (site / "rio_demo_plugin" / "__init__.py").write_text("def setup(rio):\n    pass\n")
    monkeypatch.syspath_prepend(str(site))
    rio_home = tmp_path / "rio-home"
    rio_home.mkdir()
    (rio_home / "config.json").write_text(json.dumps({"extensions": ["rio_demo_plugin"]}))

    [entry] = discover_extension_paths(rio_home)
    assert entry == (site / "rio_demo_plugin" / "__init__.py").resolve()
    rt = ExtensionRuntime()
    rt.load_paths([entry])
    assert [e.name for e in rt.loaded_extensions()] == ["rio_demo_plugin"]
    assert discover_extension_paths(rio_home, extra=[Path("rio_demo_plugin")], include_config=False)

    # A module planted in the current directory is not an installed module.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "rio_planted.py").write_text("raise RuntimeError('must not load')\n")
    monkeypatch.chdir(repo)
    monkeypatch.syspath_prepend(str(repo))
    monkeypatch.syspath_prepend("")
    with pytest.raises(ExtensionError, match="installed module does not exist"):
        discover_extension_paths(rio_home, extra=[Path("missing_rio_plugin")], include_config=False)
    (rio_home / "config.json").write_text(json.dumps({"extensions": ["rio_planted"]}))
    with pytest.raises(ExtensionError):
        discover_extension_paths(rio_home)


def test_ext_run_leaves_no_empty_run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    ext = tmp_path / "noop.py"
    ext.write_text(
        "def setup(rio):\n"
        "    rio.register_command('noop', lambda args, ctx: 0)\n"
        "    rio.register_command('keep', lambda args, ctx: (ctx.run_dir / 'x').touch())\n"
    )
    cli.app(["ext", "run", "-e", str(ext), "noop"])
    runs = tmp_path / "state" / "rio" / "runs"
    assert list(runs.iterdir()) == []
    cli.app(["ext", "run", "-e", str(ext), "keep"])
    assert [p.name for p in runs.iterdir() for p in p.iterdir()] == ["x"]
