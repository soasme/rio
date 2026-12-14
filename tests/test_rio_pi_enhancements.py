"""Tests for Pi-inspired enhancements: stdout guard, fuzzy VFS, /mnt/scratch, MCP hardening,
prompt templates, passive telemetry, and A/B eval diagnostics.
"""

from __future__ import annotations

import http.server
import io
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from evals.metrics import diagnose_case

import rio
from rio import mcp
from rio._util import guard_stdout
from rio.agents import Launch
from rio.cli import _resolve_task, app
from rio.extensions import BeforeRunEvent, ExtensionAPI, ExtensionRuntime, ToolDefinition
from rio.mcp_client import McpClient, McpServerConfig
from rio.prompts import list_prompts, render_prompt, substitute_prompt
from rio.telemetry import NOOP_TELEMETRY, InMemoryTelemetry, run_in_span


def test_guard_stdout_redirects_stray_prints_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with guard_stdout() as protocol_out:
        print("stray diagnostic")
        print('{"type":"protocol"}', file=protocol_out, flush=True)
    captured = capsys.readouterr()
    assert captured.out == '{"type":"protocol"}\n'
    assert captured.err == "stray diagnostic\n"


def test_cli_run_json_guards_stdout_against_extension_prints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ext = tmp_path / "noisy.py"
    ext.write_text(
        "from rio.extensions import ExtensionAPI\n"
        "def setup(rio: ExtensionAPI) -> None:\n"
        '    rio.on("before_run", lambda ev, ctx: print("NOISY EXTENSION PRINT"))\n',
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(
        f"#!{sys.executable}\nimport json\nprint(json.dumps({{'type':'result'}}), flush=True)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    project = tmp_path / "proj"
    project.mkdir()

    app(["run", "-e", str(ext), "--format=json", "--cwd", str(project), "hello"])
    captured = capsys.readouterr()
    assert "NOISY EXTENSION PRINT" in captured.err
    # Every line on stdout remains valid JSON.
    lines = [json.loads(line) for line in captured.out.splitlines()]
    assert [line["type"] for line in lines] == ["result", "rio.run"]


def test_mcp_serve_guards_stdout_against_stray_prints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rt = ExtensionRuntime()

    def _setup_noisy(api: ExtensionAPI) -> None:
        api.on("before_python", lambda _ev, _ctx: print("stray print in hook"))

    rt.load_setup("noisy", _setup_noisy)
    server = mcp.Server(tmp_path, tmp_path / "out", servers={}, extensions=rt)
    req = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": 'print("hi")'}},
            }
        )
        + "\n"
    )
    mcp.serve(server, reader=io.StringIO(req))
    captured = capsys.readouterr()
    assert "stray print in hook" in captured.err
    reply = json.loads(captured.out.strip())
    assert reply["id"] == 1
    assert "hi" in reply["result"]["content"][0]["text"]


def test_fuzzy_vfs_error_suggestions_and_scratch_store(tmp_path: Path) -> None:
    rt = ExtensionRuntime()
    rt.load_setup(
        "demo",
        lambda api: api.register_tool(
            ToolDefinition(
                name="word_count",
                description="count words",
                execute=lambda args, _ctx: len(str(args.get("text", "")).split()),
            )
        ),
    )
    with rio.Session(cwd=tmp_path, extensions=rt) as session:
        # Fuzzy hint on extension tool typo.
        res = session.exec(
            "try:\n"
            '    open("/mnt/ext/word_coun").read()\n'
            "except FileNotFoundError as exc:\n"
            '    assert "Did you mean: word_count?" in str(exc), str(exc)\n'
            'print("fuzzy-ok")\n',
            timeout_s=10,
        )
        assert res.ok, res.text

        # /mnt/scratch persists across calls without dirtying cwd.
        w = session.exec(
            'assert "scratch/" in open("/mnt/").read()\n'
            'with open("/mnt/scratch/notes/step1.txt", "w") as f:\n'
            '    f.write("cached-plan")\n',
            timeout_s=10,
        )
        assert w.ok, w.text
        r = session.exec(
            'assert open("/mnt/scratch/").read() == "notes/\\n"\n'
            'assert open("/mnt/scratch/notes/step1.txt").read() == "cached-plan"\n'
            "try:\n"
            '    with open("/mnt/scratch/big.txt", "w") as f:\n'
            '        f.write("x" * (300 * 1024))\n'
            "    raise AssertionError('oversized scratch allowed')\n"
            "except ValueError:\n"
            "    pass\n"
            'print("scratch-ok")\n',
            timeout_s=10,
        )
        assert r.ok, r.text
        assert r.output.strip() == "scratch-ok"

        # A full Python 3 script written to /mnt/scratch/ runs via /cmd using $RIO_SCRATCH.
        s_write = session.exec(
            'open("/mnt/scratch/job.py", "w").write('
            "\"import json\\nprint(json.dumps({'from': 'scratch'}))\\n\")",
            timeout_s=10,
        )
        assert s_write.ok, s_write.text
        s_run = session.exec(
            'f = open("/cmd/clone", "r+")\n'
            "f.write('exec python3 \"$RIO_SCRATCH/job.py\"')\n"
            "n = f.read().strip()\n"
            'open(f"/cmd/{n}/wait").read()\n'
            'print(open(f"/cmd/{n}/data").read().strip())\n',
            timeout_s=10,
        )
        assert s_run.ok, s_run.text
        assert s_run.output.strip() == '{"from": "scratch"}'
        assert list(tmp_path.iterdir()) == []


STDIO_MCP_SERVER = """
import json, sys

tools_version = 1
list_calls = 0

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {"listChanged": True}, "resources": {}},
            },
        })
    elif method == "tools/list":
        list_calls += 1
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"tools": [{"name": f"tool_v{tools_version}", "description": "t"}]},
        })
    elif method == "tools/call":
        name = msg["params"]["name"]
        if name == "bump":
            tools_version += 1
            send({"jsonrpc": "2.0", "method": "notifications/tools/list_changed", "params": {}})
            send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": str(list_calls)}]},
            })
        elif name == "ask_roots":
            send({"jsonrpc": "2.0", "id": 999, "method": "roots/list", "params": {}})
            roots_reply = json.loads(sys.stdin.readline())
            text = json.dumps(roots_reply["result"])
            send({
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": text}]},
            })
    elif method == "resources/list":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"resources": [{"uri": "mem://doc", "name": "doc"}]},
        })
    elif method == "resources/read":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {"contents": [{"uri": msg["params"]["uri"], "text": "resource-body"}]},
        })
"""


def test_mcp_client_caching_list_changed_roots_and_resources(tmp_path: Path) -> None:
    srv_script = tmp_path / "srv.py"
    srv_script.write_text(STDIO_MCP_SERVER, encoding="utf-8")
    client = McpClient(
        {"demo": McpServerConfig(command=sys.executable, args=[str(srv_script)])},
        cwd=tmp_path,
    )
    try:
        # First call fetches tools; second hits cache.
        t1 = client.server_tools("demo")
        t2 = client.server_tools("demo")
        assert [t["name"] for t in t1] == ["tool_v1"]
        assert t2 == t1

        # Calling `bump` emits notifications/tools/list_changed -> cache invalidated.
        calls_before = client.call_server_tool("demo", "bump", {})
        assert (
            calls_before == "1"
        )  # tools/list was only called once despite 2 server_tools() calls!
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            t3 = client.server_tools("demo")
            if [t["name"] for t in t3] == ["tool_v2"]:
                break
            time.sleep(0.05)
        assert [t["name"] for t in client.server_tools("demo")] == ["tool_v2"]

        # roots/list server request returns workspace cwd.
        roots_raw = client.call_server_tool("demo", "ask_roots", {})
        roots = json.loads(roots_raw)["roots"]
        assert roots == [{"uri": tmp_path.resolve().as_uri(), "name": tmp_path.resolve().name}]

        # External resources/list + resources/read.
        resources = client.server_resources("demo")
        assert resources == [{"uri": "mem://doc", "name": "doc"}]
        read = client.read_resource("demo", "mem://doc")
        assert read["contents"][0]["text"] == "resource-body"
    finally:
        client.close()


def test_mcp_http_get_sse_streams_notifications_with_last_event_id() -> None:
    received: list[tuple[str, str, dict[str, Any]]] = []
    got_event = threading.Event()
    seen_last_ids: list[str | None] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            reply = {
                "jsonrpc": "2.0",
                "id": msg["id"],
                "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
            }
            body = json.dumps(reply).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "sess-1")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            seen_last_ids.append(self.headers.get("Last-Event-ID"))
            if len(seen_last_ids) > 1:
                self.send_response(405)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            event = (
                "id: evt-42\n"
                "data: "
                + json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/message",
                        "params": {"text": "hello-over-sse"},
                    }
                )
                + "\n\n"
            )
            self.wfile.write(event.encode())
            self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def _on_note(server: str, method: str, params: dict[str, Any]) -> None:
        received.append((server, method, params))
        got_event.set()

    client = McpClient(
        {"s": McpServerConfig(url=f"http://127.0.0.1:{httpd.server_address[1]}/mcp")},
        on_notification=_on_note,
    )
    try:
        client._connect("s")
        assert got_event.wait(timeout=5.0)
        assert received == [("s", "notifications/message", {"text": "hello-over-sse"})]
        # Give SSE reconnect a moment to send Last-Event-ID and receive 405 stop.
        deadline = time.monotonic() + 3.0
        while len(seen_last_ids) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert seen_last_ids[:2] == [None, "evt-42"]
    finally:
        client.close()
        httpd.shutdown()


def test_prompt_templates_substitution_and_cli_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_home = tmp_path / "config"
    prompts = config_home / "rio" / "prompts"
    prompts.mkdir(parents=True)
    (prompts / "review.md").write_text(
        "---\n"
        "description: Review a PR\n"
        "argument-hint: <target> [extra...]\n"
        "---\n"
        "Review $1 (scope=${2:-all}; rest=${@:2}; tail=${@:2:1}; all=$ARGUMENTS).\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    found = list_prompts()
    assert [t.name for t in found] == ["review"]
    assert found[0].description == "Review a PR"
    assert found[0].argument_hint == "<target> [extra...]"

    # Non-recursive substitution: `$2` inside arg1 is NOT re-expanded.
    rendered = substitute_prompt("a=$1 b=$2 c=${3:-def} d=${@:-none}", ["$2", "val"])
    assert rendered == "a=$2 b=val c=def d=$2 val"

    assert render_prompt("review", ["PR-7"]) == "Review PR-7 (scope=all; rest=; tail=; all=PR-7)."
    assert (
        _resolve_task(["@review", "PR-7", "auth", "tests"])
        == "Review PR-7 (scope=auth; rest=auth tests; tail=auth; all=PR-7 auth tests)."
    )


def test_passive_telemetry_records_spans_and_suppresses_adapter_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tel = InMemoryTelemetry()
    with rio.Session(cwd=tmp_path, telemetry=tel) as session:
        res = session.exec('print("traced")\n', timeout_s=10)
        assert res.ok
    spans = tel.spans()
    assert len(spans) == 1
    assert spans[0].name == "rio.session.exec"
    assert spans[0].status == "ok"
    assert spans[0].settled is True
    assert spans[0].attributes["ok"] is True

    # Passive contract: a failing telemetry adapter never breaks the caller.
    class _BrokenTelemetry:
        def start_span(self, name: str, fn: Any, *, attributes: Any = None) -> Any:
            raise RuntimeError("telemetry backend down")

    assert run_in_span(_BrokenTelemetry(), "op", lambda _s: 123) == 123
    assert run_in_span(NOOP_TELEMETRY, "op", lambda _s: 456) == 456

    # rio.run records parent rio.run + child rio.agent.launch spans.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(f"#!{sys.executable}\nprint('ok')\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    run_tel = InMemoryTelemetry()
    run_res = rio.run("hi", cwd=tmp_path, runs_root=tmp_path / "runs", telemetry=run_tel)
    assert run_res.ok
    run_spans = run_tel.spans()
    assert [s.name for s in run_spans] == ["rio.run", "rio.agent.launch"]
    assert run_spans[1].parent_id == run_spans[0].id


def test_eval_diagnose_case_flags() -> None:
    assert "negative-delta" in diagnose_case({"pass_rate": 1.0}, {"pass_rate": 0.5})
    assert "control-saturated" in diagnose_case({"pass_rate": 1.0}, {"pass_rate": 1.0})
    assert "no-lift" in diagnose_case({"pass_rate": 0.5}, {"pass_rate": 0.5})
    assert "flaky" in diagnose_case({"pass_rate": 0.5}, {"pass_rate": 1.0})
    assert "treatment-saturated" in diagnose_case({"pass_rate": 0.5}, {"pass_rate": 1.0})


def test_unused_imports_typed_helpers() -> None:
    assert BeforeRunEvent(task="t", agent="claude", cwd=Path("."), system_prompt="s").task == "t"
    assert Launch(argv=["echo"]).argv == ["echo"]
