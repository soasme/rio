from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import rio
from rio import agents
from rio.agents import Run, claude, codex
from rio.cli import app
from rio.mcp import Server
from rio.sessions import SessionRecord, load_session_history

# A fake agent CLI that records its argv in the project and prints Claude-style events.
FAKE = """
import json, pathlib, sys
log = pathlib.Path("argv.jsonl")
with log.open("a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
print(json.dumps({"type": "result", "result": "done", "thread_id": "thread-1"}), flush=True)
"""


def _fake(bin_dir: Path, name: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text(f"#!{sys.executable}\n{FAKE}\n")
    exe.chmod(0o755)


def _argvs(project: Path) -> list[list[str]]:
    return [json.loads(line) for line in (project / "argv.jsonl").read_text().splitlines()]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("claude", "codex", "gemini"):
        _fake(tmp_path / "bin", name)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()
    return project


def _run(tmp_path: Path, agent_session: str | None = None, resume: bool = False) -> Run:
    return Run(
        task="go",
        cwd=tmp_path,
        home=tmp_path / "run",
        agent_session=agent_session,
        resume=resume,
    )


def test_claude_gets_or_resumes_a_session_id(tmp_path: Path) -> None:
    assert "--session-id" not in claude(_run(tmp_path)).argv
    fresh = claude(_run(tmp_path, agent_session="s-1")).argv
    assert fresh[fresh.index("--session-id") + 1] == "s-1"
    resumed = claude(_run(tmp_path, agent_session="s-1", resume=True)).argv
    assert resumed[resumed.index("--resume") + 1] == "s-1"
    assert "--session-id" not in resumed
    assert resumed[-2:] == ["--", "go"]


def test_codex_resume_uses_exec_resume(tmp_path: Path) -> None:
    fresh = codex(_run(tmp_path)).argv
    assert fresh[:2] == ["codex", "exec"] and "-C" in fresh
    resumed = codex(_run(tmp_path, agent_session="t-1", resume=True)).argv
    assert resumed[:3] == ["codex", "exec", "resume"]
    assert "-C" not in resumed
    assert resumed[-3:] == ["--", "t-1", "go"]


def test_session_record_keeps_agent_session(tmp_path: Path) -> None:
    rec = SessionRecord(run_id="r", run_dir=tmp_path, agent_session_id="s-1")
    assert SessionRecord.from_dict(rec.to_dict(), tmp_path).agent_session_id == "s-1"
    reported = SessionRecord(run_id="r", run_dir=tmp_path, usage={"session_id": "t-1"})
    assert reported.resumable_session == "t-1"
    assert SessionRecord(run_id="r", run_dir=tmp_path).resumable_session is None


def test_resume_continues_the_claude_session_in_the_same_run(env: Path, tmp_path: Path) -> None:
    root = tmp_path / "runs"
    first = rio.run("first", cwd=env, runs_root=root)
    session = load_session_history(first.run_dir).record.agent_session_id
    assert session

    second = rio.run("second", resume=first.run_id[:8], runs_root=root, model="opus")

    assert second.run_dir == first.run_dir
    a, b = _argvs(env)
    assert a[a.index("--session-id") + 1] == session
    assert b[b.index("--resume") + 1] == session
    assert b[b.index("--model") + 1] == "opus"
    assert b[-1] == "second"
    record = load_session_history(first.run_dir).record
    assert record.task == "second"
    assert record.agent_session_id == session


def test_codex_resume_needs_the_reported_thread(env: Path, tmp_path: Path) -> None:
    root = tmp_path / "runs"
    quiet = rio.run("x", agent="codex", cwd=env, runs_root=root)
    with pytest.raises(ValueError, match="no codex session ID"):
        rio.run("y", resume=quiet.run_id, runs_root=root)
    loud = rio.run("x", agent="codex", cwd=env, runs_root=root, output_format="json")
    rio.run("y", resume=loud.run_id, runs_root=root, output_format="json")
    assert _argvs(env)[-1][-3:] == ["--", "thread-1", "y"]


def test_resume_rejects_mismatches(env: Path, tmp_path: Path) -> None:
    root = tmp_path / "runs"
    first = rio.run("first", cwd=env, runs_root=root)
    with pytest.raises(ValueError, match="used claude, not codex"):
        rio.run("x", resume=first.run_id, agent="codex", runs_root=root)
    with pytest.raises(ValueError, match="ran in"):
        rio.run("x", resume=first.run_id, cwd=tmp_path, runs_root=root)
    with pytest.raises(ValueError, match="either resume or run_id"):
        rio.run("x", resume=first.run_id, run_id="abc", runs_root=root)
    with pytest.raises(FileNotFoundError):
        rio.run("x", resume="ffffffff", runs_root=root)
    gem = rio.run("first", agent="gemini", cwd=env, runs_root=root)
    with pytest.raises(ValueError, match="cannot resume gemini"):
        rio.run("x", resume=gem.run_id, runs_root=root)


def test_cli_resume(env: Path, tmp_path: Path) -> None:
    app(["run", "--cwd", str(env), "first"])
    [run_dir] = list((tmp_path / "state" / "rio" / "runs").iterdir())
    app(["run", "--resume", run_dir.name[:6], "second"])
    a, b = _argvs(env)
    assert b[b.index("--resume") + 1] == a[a.index("--session-id") + 1]
    with pytest.raises(SystemExit):
        app(["run", "--resume", run_dir.name, "--agent", "codex", "third"])


def test_output_numbering_continues_in_a_reused_run_dir(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "0007.txt").write_text("old")
    (out / "cmd-0.out").write_text("")
    server = Server(tmp_path, out)
    try:
        server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": "print(1)"}},
            }
        )
    finally:
        server.close()
    assert (out / "0007.txt").read_text() == "old"
    assert (out / "0008.txt").read_text() == "1\n"
