from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import rio
from rio import agents, verify
from rio.verify import MAX_FIXES, VerifyResult, feedback, run_verify

# A fake agent CLI: records argv; "fixes" the project only when told a check failed
# and FIX_ON is in the project.
FAKE = """
import json, pathlib, sys
pathlib.Path("argv.jsonl").open("a").write(json.dumps(sys.argv[1:]) + "\\n")
if "verify command" in sys.argv[-1] and pathlib.Path("FIX_ON").exists():
    pathlib.Path("fixed").write_text("yes")
print(json.dumps({"type": "result", "result": "done", "thread_id": "thread-1"}), flush=True)
"""
CHECK = "test -f fixed || { echo 'assert failed: fixed missing'; exit 3; }"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("claude", "codex"):
        exe = bin_dir / name
        exe.write_text(f"#!{sys.executable}\n{FAKE}\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    proj = tmp_path / "project"
    proj.mkdir()
    return proj


def _argvs(project: Path) -> list[list[str]]:
    return [json.loads(line) for line in (project / "argv.jsonl").read_text().splitlines()]


def test_passing_check_ends_the_run(project: Path, tmp_path: Path) -> None:
    (project / "fixed").write_text("already")
    result = rio.run("go", cwd=project, verify=CHECK, runs_root=tmp_path / "runs")
    assert result.returncode == 0
    assert len(_argvs(project)) == 1
    assert (result.run_dir / "out" / "verify-1.txt").read_text() == ""


def test_failed_check_goes_back_to_the_same_session(project: Path, tmp_path: Path) -> None:
    (project / "FIX_ON").write_text("")
    result = rio.run(
        "go", cwd=project, verify=CHECK, runs_root=tmp_path / "runs", output_format="json"
    )
    assert result.returncode == 0
    first, second = _argvs(project)
    session = first[first.index("--session-id") + 1]
    assert second[second.index("--resume") + 1] == session
    assert "exit code 3" in second[-1] and "assert failed: fixed missing" in second[-1]
    checks = [e for e in result.events if e.get("type") == "rio.verify"]
    assert [(e["fix"], e["returncode"]) for e in checks] == [(0, 3), (1, 0)]


def test_check_that_never_passes_fails_the_run(project: Path, tmp_path: Path) -> None:
    result = rio.run("go", cwd=project, verify=CHECK, runs_root=tmp_path / "runs")
    assert result.returncode == 1
    assert len(_argvs(project)) == 1 + MAX_FIXES
    assert f"verify command failed after {MAX_FIXES} fixes (exit 3)" in result.stderr


def test_codex_without_session_gets_the_task_again(project: Path, tmp_path: Path) -> None:
    (project / "FIX_ON").write_text("")
    result = rio.run(
        "build it", agent="codex", cwd=project, verify=CHECK, runs_root=tmp_path / "runs"
    )
    assert result.returncode == 0
    second = _argvs(project)[1]
    assert second[0] == "exec" and second[1] != "resume"
    assert second[-1].startswith("build it\n\nThe task is not done")


def test_codex_with_session_resumes(project: Path, tmp_path: Path) -> None:
    (project / "FIX_ON").write_text("")
    rio.run(
        "build it",
        agent="codex",
        cwd=project,
        verify=CHECK,
        runs_root=tmp_path / "runs",
        output_format="json",
    )
    second = _argvs(project)[1]
    assert second[:2] == ["exec", "resume"]
    assert second[-2] == "thread-1"


def test_feedback_keeps_the_tail(tmp_path: Path) -> None:
    long = "x" * 5000 + "END"
    text = feedback("make check", VerifyResult(returncode=2, output=long), 1)
    assert "`make check` failed with exit code 2" in text
    assert "(fix 1 of 3)" in text
    assert "[earlier output omitted]" in text and text.rstrip("`\n").endswith("END")


def test_verify_timeout_kills_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify, "VERIFY_TIMEOUT_S", 1)
    result = run_verify("echo started; sleep 30", tmp_path, tmp_path / "out" / "v.txt")
    assert result.returncode == 124
    assert result.output.startswith("started\n")
    assert "killed after 1s timeout" in (tmp_path / "out" / "v.txt").read_text()
