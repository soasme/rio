"""Tests for Rio's stable top-level Python library API (``import rio``)."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

import rio
from rio import (
    API_VERSION,
    CodeResult,
    ExtensionAPI,
    ExtensionContext,
    ExtensionRuntime,
    RunResult,
    Session,
    ToolDefinition,
    exec_code,
    list_runs,
    parse_json_line,
    steer,
)
from rio.inbox import EventInbox


def _write_fake_agent(bin_dir: Path, name: str, script_body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_top_level_exports_and_py_typed() -> None:
    assert API_VERSION == 1
    assert isinstance(rio.__version__, str) and rio.__version__
    for name in rio.__all__:
        assert hasattr(rio, name), f"Missing export in rio: {name}"
    py_typed = Path(rio.__file__).with_name("py.typed")
    assert py_typed.is_file()


def test_exec_code_returns_structured_code_result(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("plan9\n", encoding="utf-8")
    res = exec_code('print(open("hello.txt").read().strip())\n', cwd=tmp_path, timeout_s=10)
    assert isinstance(res, CodeResult)
    assert res.ok is True
    assert res.returncode == 0
    assert res.timed_out is False
    assert res.cancelled is False
    assert res.worker_error is False
    assert res.output == "plan9\n"
    assert res.text.startswith("plan9\n[exit 0, ")
    payload = res.to_dict()
    assert payload["ok"] is True
    assert payload["returncode"] == 0
    assert payload["output"] == "plan9\n"


def test_exec_code_explicit_out_file_keeps_parent_clean(tmp_path: Path) -> None:
    out_dir = tmp_path / "outputs"
    out_dir.mkdir()
    out_file = out_dir / "call.txt"
    res = exec_code('print("stored")\n', cwd=tmp_path, out=out_file, timeout_s=10)
    assert res.ok
    assert res.out_file == out_file.resolve()
    assert out_file.read_text(encoding="utf-8") == "stored\n"
    assert sorted(p.name for p in out_dir.iterdir()) == ["call.txt"]


def test_exec_code_nonzero_exit_and_validation(tmp_path: Path) -> None:
    res = exec_code("raise SystemExit(7)\n", cwd=tmp_path, timeout_s=10)
    assert res.ok is False
    assert res.returncode == 7

    with pytest.raises(ValueError, match="timeout_s"):
        exec_code("print(1)", cwd=tmp_path, timeout_s=0)
    with pytest.raises(ValueError, match="timeout_s"):
        exec_code("print(1)", cwd=tmp_path, timeout_s=True)
    with pytest.raises(FileNotFoundError, match="does not exist"):
        exec_code("print(1)", cwd=tmp_path / "missing")


def test_exec_code_cancellation(tmp_path: Path) -> None:
    cancel = threading.Event()

    def _trigger() -> None:
        time.sleep(0.2)
        cancel.set()

    threading.Thread(target=_trigger, daemon=True).start()
    res = exec_code("while True:\n    pass\n", cwd=tmp_path, timeout_s=10, cancel=cancel)
    assert res.ok is False
    assert res.cancelled is True


def test_session_persists_vfs_extensions_steering_and_snapshots(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("v1\n", encoding="utf-8")
    rt = ExtensionRuntime()
    state = {"phase": "init"}

    def setup(api: ExtensionAPI) -> None:
        def _write(_rest: list[str], body: str, _ctx: ExtensionContext) -> str:
            state["phase"] = body.strip()
            return "ok\n"

        api.register_vfs(
            "state",
            description="workflow state",
            read=lambda _rest, _slash, _ctx: state["phase"] + "\n",
            write=_write,
        )
        api.register_tool(
            ToolDefinition(
                name="double",
                description="Double an integer",
                input_schema={"type": "object", "properties": {"n": {"type": "integer"}}},
                execute=lambda args, _ctx: {"result": int(args["n"]) * 2},
            )
        )

    rt.load_setup("demo", setup)

    with Session(cwd=tmp_path, extensions=rt) as session:
        snap = session.create_snapshot(label="before")
        first = session.exec(
            'with open("/mnt/state/now", "w") as f:\n'
            '    f.write("running")\n'
            'with open("note.txt", "w") as f:\n'
            '    f.write("v2\\n")\n',
            timeout_s=10,
        )
        assert first.ok

        session.steer("check phase", sender="tester")
        second = session.exec(
            'phase = open("/mnt/state/now").read().strip()\n'
            'with open("/mnt/ext/double", "r+") as f:\n'
            '    f.write(repr({"n": 21}))\n'
            "    doubled = eval(f.read())\n"
            'inbox = open("/mnt/inbox").read()\n'
            'print(phase, doubled["result"], "check phase" in inbox)\n',
            timeout_s=10,
        )
        assert second.ok
        assert second.output.strip() == "running 42 True"

        restored = session.restore_snapshot(snap.snapshot_id, force=True)
        assert restored.snapshot_id == snap.snapshot_id
        assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "v1\n"

    # Closed session rejects new operations and close() is idempotent.
    session.close()
    with pytest.raises(RuntimeError, match="closed"):
        session.exec("print(1)")
    with pytest.raises(RuntimeError, match="closed"):
        session.steer("too late")


def test_rio_run_captures_json_events_and_streams_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_agent(
        bin_dir,
        "claude",
        """
import json, sys
print(json.dumps({"type": "system", "argv": sys.argv[1:]}), flush=True)
print("plain warning line", flush=True)
result = {"type": "result", "subtype": "success", "text": "all good", "total_cost_usd": 0.25}
print(json.dumps(result), flush=True)
print("diag stderr", file=sys.stderr, flush=True)
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    project = tmp_path / "project"
    project.mkdir()
    runs_root = tmp_path / "runs"

    streamed_events: list[dict[str, Any]] = []
    streamed_lines: list[str] = []
    result = rio.run(
        "Say hello",
        agent="claude",
        model="sonnet",
        thinking="high",
        cwd=project,
        output_format="json",
        runs_root=runs_root,
        on_event=streamed_events.append,
        on_stdout=streamed_lines.append,
    )

    assert isinstance(result, RunResult)
    assert result.ok is True
    assert result.returncode == 0
    assert result.agent == "claude"
    assert result.model == "sonnet"
    assert result.thinking == "high"
    assert result.output_format == "json"
    assert result.run_dir.parent == runs_root
    assert result.stderr == "diag stderr\n"
    assert len(streamed_lines) == 3
    assert result.events == streamed_events
    assert len(result.events) == 3
    assert result.events[0]["type"] == "system"
    seen_argv = result.events[0]["argv"]
    assert "--output-format" in seen_argv
    assert seen_argv[seen_argv.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in seen_argv
    assert result.events[1] == {"type": "rio.stdout", "text": "plain warning line"}
    assert result.events[2] == {
        "type": "result",
        "subtype": "success",
        "text": "all good",
        "total_cost_usd": 0.25,
    }
    meter = json.loads((result.run_dir / "meter.json").read_text())
    assert meter["cost_usd"] == 0.25

    summary = result.to_dict()
    assert summary["type"] == "rio.run"
    assert summary["ok"] is True
    assert summary["run_id"] == result.run_id
    assert summary["output_format"] == "json"


def test_rio_run_works_from_worker_thread_and_supports_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_agent(
        bin_dir,
        "agy",
        """
import time
print('{"type":"init"}', flush=True)
time.sleep(30)
""",
    )
    monkeypatch.setenv("PATH", str(bin_dir))
    project = tmp_path / "project"
    project.mkdir()
    runs_root = tmp_path / "runs"

    cancel = threading.Event()
    holder: dict[str, RunResult] = {}
    errors: list[BaseException] = []

    def _on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "init":
            cancel.set()

    def _worker() -> None:
        try:
            holder["result"] = rio.run(
                "long task",
                agent="agy",
                cwd=project,
                output_format="json",
                runs_root=runs_root,
                cancel=cancel,
                on_event=_on_event,
            )
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=15)
    assert not thread.is_alive()
    assert not errors
    assert holder["result"].returncode != 0
    # agy staged .agents/mcp_config.json must be cleaned up on cancellation.
    assert not (project / ".agents" / "mcp_config.json").exists()


def test_rio_run_validation_errors(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="task must be a nonempty"):
        rio.run("   ", cwd=tmp_path)
    with pytest.raises(ValueError, match="Unknown agent"):
        rio.run("hi", agent="cursor", cwd=tmp_path)
    with pytest.raises(ValueError, match="Unknown format"):
        rio.run("hi", output_format=cast(Any, "yaml"), cwd=tmp_path)
    with pytest.raises(ValueError, match="does not support thought_level"):
        rio.run("hi", agent="gemini", thinking="high", cwd=tmp_path)
    with pytest.raises(FileNotFoundError, match="does not exist"):
        rio.run("hi", cwd=tmp_path / "nope")


def test_top_level_list_runs_and_steer(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    run_dir = runs_root / "run-abc"
    cwd = tmp_path / "proj"
    cwd.mkdir()
    inbox = EventInbox(run_dir, cwd, register=True)
    try:
        active = list_runs(runs_root=runs_root)
        assert [r.run_id for r in active] == ["run-abc"]
        assert steer("run-abc", "pivot now", runs_root=runs_root) is True
        events = inbox.drain_undelivered()
        assert len(events) == 1
        assert events[0].body == "pivot now"
    finally:
        inbox.close()


def test_parse_json_line_handles_objects_and_non_objects() -> None:
    assert parse_json_line('{"type":"ok","n":1}\n') == {"type": "ok", "n": 1}
    assert parse_json_line("[1, 2, 3]\n") == {"type": "rio.stdout", "text": "[1, 2, 3]"}
    assert parse_json_line("not json\n") == {"type": "rio.stdout", "text": "not json"}
