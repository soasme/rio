from __future__ import annotations

from pathlib import Path

import pytest

import rio_memory
from rio.api import runs_dir
from rio.extensions import BeforeRunEvent, ExtensionContext, ExtensionRuntime
from rio.mcp import Server
from rio.sessions import SessionRecord, write_session_meta
from rio_memory import (
    MAX_NOTE_BYTES,
    memory_dir,
    project_root,
    prompt_section,
    write_note,
)


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # Rio uses a legacy ~/.rio while the XDG directory does not exist; create it.
    (tmp_path / "state" / "rio").mkdir(parents=True)
    assert runs_dir().is_relative_to(tmp_path)
    return tmp_path / "state"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    (root / "src" / "pkg").mkdir(parents=True)
    return root.resolve()


def _record(run_id: str, cwd: Path, task: str, final: str = "", started: str = "") -> None:
    run_dir = runs_dir() / run_id
    run_dir.mkdir(parents=True)
    write_session_meta(
        run_dir,
        SessionRecord(
            run_id=run_id,
            run_dir=run_dir,
            task=task,
            agent="claude",
            cwd=str(cwd),
            status="done",
            returncode=0,
            started_at=started,
            final_text=final,
        ),
    )


def test_project_root(project: Path, tmp_path: Path) -> None:
    assert project_root(project / "src" / "pkg") == project
    plain = tmp_path / "plain"
    plain.mkdir()
    assert project_root(plain) == plain.resolve()
    assert memory_dir(project) != memory_dir(plain.resolve())


def test_notes(project: Path) -> None:
    d = memory_dir(project)
    assert write_note(d, "build.md", "How to build\n\nmake check\n") == "saved build.md (25 bytes)"
    write_note(d, "a-decision.md", "\n  Use uv, not pip  \nbecause...")
    assert rio_memory.index(d) == "a-decision.md: Use uv, not pip\nbuild.md: How to build\n"
    assert write_note(d, "build.md", "  \n") == "deleted build.md"
    assert not (d / "build.md").exists()
    for bad in ("../x.md", "Build.md", "x.txt", ".md", "a/b.md"):
        with pytest.raises(PermissionError, match="Note names"):
            write_note(d, bad, "x")
    with pytest.raises(ValueError, match="at most"):
        write_note(d, "big.md", "x" * (MAX_NOTE_BYTES + 1))
    assert oct(d.stat().st_mode & 0o777) == "0o700"


def test_note_limit(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rio_memory, "MAX_NOTES", 2)
    d = memory_dir(project)
    write_note(d, "a.md", "a")
    write_note(d, "b.md", "b")
    write_note(d, "a.md", "a again")  # replacing is fine
    with pytest.raises(PermissionError, match="2 notes already"):
        write_note(d, "c.md", "c")


def test_prompt_section(project: Path, tmp_path: Path) -> None:
    _record("r1", project / "src", "fix the parser", "Fixed; 3 tests added.", "2026-12-01T10:00")
    _record("r2", tmp_path, "elsewhere")
    _record("me", project, "current run")
    assert "the 1 earlier runs here" in prompt_section(project, run_id="me")
    assert "No notes yet." in prompt_section(project)
    write_note(memory_dir(project), "build.md", "How to build\nmake check")
    assert prompt_section(project).endswith("Notes:\nbuild.md: How to build\n")


def test_before_run_appends_once(project: Path) -> None:
    rt = ExtensionRuntime()
    rt.load_setup("rio_memory", rio_memory.setup)
    ctx = ExtensionContext(cwd=project, run_dir=project, run_id="me", mode="run", runtime=rt)

    def event(iteration: int) -> BeforeRunEvent:
        return BeforeRunEvent(
            task="t", agent="claude", cwd=project, system_prompt="BASE", iteration=iteration
        )

    first = rt.dispatch_before_run(event(0), ctx)
    assert "## Project memory" in first.system_prompt
    assert first.system_prompt.startswith("BASE")
    assert rt.dispatch_before_run(event(1), ctx).system_prompt == "BASE"


def test_codemode(project: Path) -> None:
    _record("old", project, "set up CI", "CI runs make check.", "2026-12-01T10:00")
    rt = ExtensionRuntime()
    rt.load_setup("rio_memory", rio_memory.setup)
    server = Server(project, project / ".out", extensions=rt)

    def call(code: str) -> str:
        r = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": code}},
            }
        )
        assert r is not None
        return r["result"]["content"][0]["text"]

    try:
        out = call(
            'with open("/mnt/memory/build.md", "w") as f:\n'
            '    f.write("How to build\\nuv sync; make check")\n'
            'print(open("/mnt/memory/").read())\n'
            'print(open("/mnt/memory/build.md").read())\n'
            'print(open("/mnt/memory/sessions").read())\n'
        )
        assert out.startswith("index\nsessions\nbuild.md\n")
        assert "uv sync; make check" in out
        assert "2026-12-01T10:00 old done exit 0: set up CI -> CI runs make check." in out
        assert "Not writable" in call('open("/mnt/memory/index", "w").write("x")')
        assert "No such note" in call('print(open("/mnt/memory/gone.md").read())')
    finally:
        server.close()
