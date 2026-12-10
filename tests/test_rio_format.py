"""Tests for ``--format=json|compact`` across agents and CLI commands."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from rio import agents
from rio.agents import AGENTS, Run, validate_output_format
from rio.cli import app
from rio.inbox import EventInbox
from rio.version import current_version


def _write_fake_cli(bin_dir: Path, name: str, script_body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def test_agent_launchers_add_json_stream_flags_only_for_json_format(tmp_path: Path) -> None:
    compact_claude = AGENTS["claude"](Run(task="t", cwd=tmp_path, home=tmp_path / "r")).argv
    assert "--output-format" not in compact_claude
    assert "--verbose" not in compact_claude

    json_claude = AGENTS["claude"](
        Run(task="t", cwd=tmp_path, home=tmp_path / "r", output_format="json")
    ).argv
    assert json_claude[json_claude.index("--output-format") + 1] == "stream-json"
    assert "--verbose" in json_claude

    compact_codex = AGENTS["codex"](Run(task="t", cwd=tmp_path, home=tmp_path / "r")).argv
    assert "--json" not in compact_codex
    json_codex = AGENTS["codex"](
        Run(task="t", cwd=tmp_path, home=tmp_path / "r", output_format="json")
    ).argv
    assert "--json" in json_codex

    compact_gemini = AGENTS["gemini"](Run(task="t", cwd=tmp_path, home=tmp_path / "r")).argv
    assert "--output-format" not in compact_gemini
    json_gemini = AGENTS["gemini"](
        Run(task="t", cwd=tmp_path, home=tmp_path / "r", output_format="json")
    ).argv
    assert json_gemini[json_gemini.index("--output-format") + 1] == "stream-json"

    compact_agy = AGENTS["agy"](Run(task="t", cwd=tmp_path, home=tmp_path / "r")).argv
    assert "--output-format" not in compact_agy
    json_agy = AGENTS["agy"](
        Run(task="t", cwd=tmp_path, home=tmp_path / "r", output_format="json")
    ).argv
    assert json_agy[json_agy.index("--output-format") + 1] == "stream-json"


def test_validate_output_format() -> None:
    assert validate_output_format("compact") == "compact"
    assert validate_output_format("json") == "json"
    with pytest.raises(ValueError, match="Unknown format"):
        validate_output_format("yaml")
    with pytest.raises(ValueError, match="Unknown format"):
        Run(task="t", cwd=Path("."), home=Path("."), output_format=cast(Any, "yaml"))


def test_cli_run_rejects_unknown_format() -> None:
    with pytest.raises(SystemExit) as exc:
        app(["run", "--format=yaml", "hello"])
    assert exc.value.code == 2


def test_cli_run_json_streams_ndjson_and_emits_rio_run_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "codex",
        """
import json, sys
print(json.dumps({"type": "thread.started", "argv": sys.argv[1:]}), flush=True)
print("raw stdout line", flush=True)
print(json.dumps({"type": "turn.completed", "status": "ok"}), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    app(["run", "--agent", "codex", "--format=json", "--cwd", str(project), "do work"])
    captured = capsys.readouterr()
    assert captured.err == ""

    lines = [json.loads(line) for line in captured.out.splitlines()]
    assert len(lines) == 4
    assert lines[0]["type"] == "thread.started"
    assert "--json" in lines[0]["argv"]
    assert lines[1] == {"type": "rio.stdout", "text": "raw stdout line"}
    assert lines[2] == {"type": "turn.completed", "status": "ok"}
    assert lines[3]["type"] == "rio.run"
    assert lines[3]["agent"] == "codex"
    assert lines[3]["output_format"] == "json"
    assert lines[3]["returncode"] == 0
    assert lines[3]["ok"] is True


def test_cli_run_json_nonzero_exit_still_emits_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "claude",
        """
import json, sys
print(json.dumps({"type": "result", "is_error": True}), flush=True)
raise SystemExit(3)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    with pytest.raises(SystemExit) as exc:
        app(["run", "--format", "json", "--cwd", str(project), "fail task"])
    assert exc.value.code == 3
    captured = capsys.readouterr()
    assert captured.err == ""
    lines = [json.loads(line) for line in captured.out.splitlines()]
    assert lines[0] == {"type": "result", "is_error": True}
    assert lines[1]["type"] == "rio.run"
    assert lines[1]["returncode"] == 3
    assert lines[1]["ok"] is False


def test_cli_run_json_missing_cli_emits_json_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())

    with pytest.raises(SystemExit) as exc:
        app(["run", "--agent", "codex", "--format=json", "--cwd", str(tmp_path), "task"])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    err_obj = json.loads(captured.out)
    assert err_obj == {
        "type": "rio.error",
        "error": "codex is not installed or not on PATH",
        "returncode": 1,
    }


def test_cli_subcommands_support_json_and_compact_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    project = tmp_path / "project"
    project.mkdir()
    (project / "a.txt").write_text("alpha\n", encoding="utf-8")

    # version
    app(["version", "--format=json"])
    assert json.loads(capsys.readouterr().out) == {"version": current_version()}
    app(["version", "--format=compact"])
    assert capsys.readouterr().out.strip() == current_version()

    # ext list
    app(["ext", "list", "--format=json"])
    ext_data = json.loads(capsys.readouterr().out)
    assert set(ext_data) == {
        "extensions",
        "commands",
        "tools",
        "vfs",
        "mcp_servers",
        "flags",
        "backend",
        "ui",
    }
    assert ext_data["extensions"] == []
    assert ext_data["backend"] is None
    assert ext_data["ui"] is None

    # snapshot create / list / restore
    app(["snapshot", "create", "--cwd", str(project), "--label", "init", "--format=json"])
    snap = json.loads(capsys.readouterr().out)
    assert snap["label"] == "init"
    snap_id = snap["snapshot_id"]

    app(["snapshot", "list", "--cwd", str(project), "--format=json"])
    listed = json.loads(capsys.readouterr().out)
    assert [item["snapshot_id"] for item in listed["snapshots"]] == [snap_id]

    (project / "a.txt").write_text("beta\n", encoding="utf-8")
    app(["snapshot", "restore", snap_id, "--cwd", str(project), "--force", "--format=json"])
    restored = json.loads(capsys.readouterr().out)
    assert restored["snapshot_id"] == snap_id
    assert "a.txt" in restored["restored"]

    # steer --list and steer message
    runs_root = tmp_path / "state" / "rio" / "runs"
    inbox = EventInbox(runs_root / "run-1", project, register=True)
    try:
        app(["steer", "--list", "--format=json"])
        active = json.loads(capsys.readouterr().out)
        assert [r["run_id"] for r in active["runs"]] == ["run-1"]

        app(["steer", "--run", "run-1", "--format=json", "focus", "on", "tests"])
        steered = json.loads(capsys.readouterr().out)
        assert steered == {"run_id": "run-1", "live": True, "status": "steered"}
    finally:
        inbox.close()
