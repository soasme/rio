"""Tests for persistent session recording and ``rio session`` history inspection."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from rio import agents
from rio.cli import app
from rio.sessions import (
    SessionRecord,
    list_sessions,
    load_session_history,
    normalize_session_ref,
    resolve_session,
    write_session_meta,
)


def _write_fake_cli(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_rio_session_inspects_full_history_from_printed_status_bar_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "claude",
        """
import json
print(json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}), flush=True)
print(json.dumps({
    "type": "assistant",
    "message": {"content": [{"type": "thinking", "thinking": "Inspecting Makefile"}]},
}), flush=True)
print(json.dumps({
    "type": "assistant",
    "message": {"content": [{
        "type": "tool_use",
        "name": "mcp__rio__python",
        "input": {"code": "print('hello from tool')"},
    }]},
}), flush=True)
print(json.dumps({
    "type": "user",
    "message": {
        "content": [{"type": "tool_result", "content": "hello from tool\\n[exit 0, 0.1s]"}]
    },
}), flush=True)
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "result": "Makefile checked and ready.",
    "total_cost_usd": 0.0055,
    "duration_api_ms": 900,
    "usage": {"input_tokens": 900, "output_tokens": 100},
}), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setenv("RIO_PROGRESS", "1")
    monkeypatch.delenv("RIO_STATUS_BAR", raising=False)
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    # 1. Run rio and extract the short session ID from the printed status bar
    app(["run", "--cwd", str(project), "check makefile"])
    run_out = capsys.readouterr()
    assert run_out.out == "Makefile checked and ready.\n"
    match = re.search(r"session:([0-9a-f]{8})", run_out.err)
    assert match is not None
    short_id = match.group(1)

    # 2. Inspect by short ID (copied directly from status bar)
    app(["session", short_id])
    inspected = capsys.readouterr().out
    assert "check makefile" in inspected
    assert "Inspecting Makefile" in inspected
    assert "mcp__rio__python" in inspected
    assert "print('hello from tool')" in inspected
    assert "hello from tool" in inspected
    assert "Makefile checked and ready." in inspected
    assert "1,000 tokens" in inspected
    assert "$0.0055" in inspected

    # 3. Inspect using literal "session:<id>" token and using default (latest)
    app(["session", f"session:{short_id}"])
    assert "Makefile checked and ready." in capsys.readouterr().out

    app(["session"])
    assert "Makefile checked and ready." in capsys.readouterr().out

    # 4. Inspect in JSON format
    app(["session", short_id, "--format=json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["session"]["run_id"].startswith(short_id)
    assert payload["session"]["task"] == "check makefile"
    assert payload["session"]["status"] == "done"
    assert payload["session"]["final_text"] == "Makefile checked and ready."
    assert len(payload["events"]) == 5

    # 5. List sessions (compact and JSON)
    app(["session", "--list"])
    listed_text = capsys.readouterr().out
    assert short_id in listed_text
    assert "check makefile" in listed_text

    app(["session", "--list", "--format=json"])
    listed_json = json.loads(capsys.readouterr().out)
    assert len(listed_json["sessions"]) == 1
    assert listed_json["sessions"][0]["run_id"].startswith(short_id)


def test_session_resolution_handles_prefix_ambiguity_missing_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    assert normalize_session_ref("session:abcd1234") == "abcd1234"
    assert normalize_session_ref("last") is None
    assert normalize_session_ref("latest") is None
    assert normalize_session_ref(None) is None

    # Empty runs directory
    with pytest.raises(FileNotFoundError, match="No sessions found"):
        resolve_session(None, root=root)

    # Populate two runs sharing a prefix
    r1 = root / "aaaa1111bbbb2222"
    r2 = root / "aaaa9999cccc3333"
    write_session_meta(
        r1,
        SessionRecord(
            run_id=r1.name,
            run_dir=r1,
            task="first",
            agent="claude",
            status="done",
            returncode=0,
            started_at="2026-12-11T00:00:01+00:00",
        ),
    )
    write_session_meta(
        r2,
        SessionRecord(
            run_id=r2.name,
            run_dir=r2,
            task="second",
            agent="codex",
            status="done",
            returncode=0,
            started_at="2026-12-11T00:00:02+00:00",
        ),
    )

    assert [r.run_id for r in list_sessions(root)] == [r2.name, r1.name]
    assert resolve_session(None, root=root) == r2
    assert resolve_session("aaaa1111", root=root) == r1
    assert resolve_session(r1.name, root=root) == r1

    with pytest.raises(ValueError, match="Ambiguous"):
        resolve_session("aaaa", root=root)
    with pytest.raises(FileNotFoundError, match="Session not found"):
        resolve_session("ffff0000", root=root)
    with pytest.raises(ValueError, match="Invalid session ID"):
        resolve_session("../etc/passwd", root=root)

    # CLI error reporting in JSON format
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    with pytest.raises(SystemExit) as exc:
        app(["session", "missing99", "--format=json"])
    assert exc.value.code == 1
    err = json.loads(capsys.readouterr().out)
    assert err["type"] == "rio.error"
    assert "Session not found" in err["error"]

    # Direct load_session_history returns clean record
    hist = load_session_history(r1)
    assert hist.record.task == "first"
    assert hist.events == []


def test_rio_session_inspects_agy_history_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "agy",
        """
import json
print(json.dumps({"event": "init", "conversation_id": "agy-1", "init": {"cwd": "."}}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "step_index": 1,
        "state": "ACTIVE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {"name": "run_command", "parameters": {"CommandLine": "echo hi"}},
    },
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "step_index": 1,
        "state": "DONE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {"name": "run_command", "output": "hi"},
    },
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "step_index": 2,
        "state": "ACTIVE",
        "step_type": "agent_response",
        "text_delta": "Agy completed.",
    },
}), flush=True)
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": "agy-1",
        "status": "SUCCESS",
        "response": "Agy completed.",
        "duration_seconds": 2.0,
        "usage": {"input_tokens": 600, "output_tokens": 40, "total_tokens": 640},
    },
}), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setenv("RIO_PROGRESS", "1")
    monkeypatch.delenv("RIO_STATUS_BAR", raising=False)
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    app(["run", "-a", "agy", "--cwd", str(project), "say hi"])
    run_out = capsys.readouterr()
    assert run_out.out == "Agy completed.\n"

    app(["session"])
    inspected = capsys.readouterr().out
    assert "[tool] run_command" in inspected
    assert "echo hi" in inspected
    assert "[tool_result]" in inspected
    assert "Agy completed." in inspected
    assert "640 tokens" in inspected
