"""rio-memory: project notes and earlier sessions that carry across runs.

A Rio extension that mounts ``/mnt/memory`` for the project (the git root
containing the working directory, or the directory itself):

- ``/mnt/memory/index``: one line per note, ``name.md: first line``.
- ``/mnt/memory/sessions``: earlier runs in this project, newest first.
- ``/mnt/memory/NAME.md``: a note. A write replaces it; an empty write deletes it.

Before each run, the index and the number of earlier sessions are added to the
system prompt, so the model knows what it already learned without searching.
Notes live outside the repository, next to Rio's runs directory, and only the
model running for this user writes them. Enable with
``"extensions": ["rio_memory"]``.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path

from rio.api import runs_dir
from rio.extensions import BeforeRunEvent, BeforeRunResult, ExtensionAPI, ExtensionContext
from rio.sessions import SessionRecord, list_sessions

EXTENSION_API_VERSION = 1
__version__ = "0.1.0"
MAX_NOTE_BYTES = 16 * 1024
MAX_NOTES = 100
SESSIONS_SHOWN = 20
SESSIONS_SCANNED = 500
INDEX_LINE_CHARS = 120
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}\.md")


def project_root(cwd: Path) -> Path:
    """The git root containing ``cwd``, else ``cwd``."""
    start = cwd.resolve()
    for path in (start, *start.parents):
        if (path / ".git").exists():
            return path
    return start


def memory_dir(project: Path) -> Path:
    """Notes for ``project``: ``<runs>/../memory/<sha256 of the path>/``."""
    digest = hashlib.sha256(str(project).encode()).hexdigest()[:16]
    return runs_dir().parent / "memory" / digest


def _notes(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if NAME_RE.fullmatch(p.name) and p.is_file())


def index(directory: Path) -> str:
    lines = []
    for note in _notes(directory):
        text = note.read_text(encoding="utf-8", errors="replace")
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        lines.append(f"{note.name}: {first[:INDEX_LINE_CHARS]}")
    return "".join(f"{line}\n" for line in lines)


def write_note(directory: Path, name: str, text: str) -> str:
    """Replace note ``name`` with ``text``; empty ``text`` deletes it."""
    if not NAME_RE.fullmatch(name):
        raise PermissionError(f"Note names look like 'build-steps.md' (a-z, 0-9, -): {name!r}")
    target = directory / name
    if not text.strip():
        target.unlink(missing_ok=True)
        return f"deleted {name}"
    data = text.encode()
    if len(data) > MAX_NOTE_BYTES:
        raise ValueError(f"A note holds at most {MAX_NOTE_BYTES} bytes; this is {len(data)}")
    if not target.exists() and len(_notes(directory)) >= MAX_NOTES:
        raise PermissionError(f"{MAX_NOTES} notes already; merge or delete some first")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, target)
    return f"saved {name} ({len(data)} bytes)"


def _in_project(record: SessionRecord, project: Path) -> bool:
    if not record.cwd:
        return False
    cwd = Path(record.cwd)
    return cwd == project or cwd.is_relative_to(project)


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def earlier_sessions(project: Path, exclude: str = "") -> list[SessionRecord]:
    records = list_sessions(limit=SESSIONS_SCANNED)
    return [r for r in records if r.run_id != exclude and _in_project(r, project)]


def sessions_text(records: list[SessionRecord]) -> str:
    lines = []
    for r in records[:SESSIONS_SHOWN]:
        code = "" if r.returncode is None else f" exit {r.returncode}"
        lines.append(
            f"{r.started_at[:16]} {r.run_id[:8]} {r.status}{code}: {_one_line(r.task, 100)}"
            + (f" -> {_one_line(r.final_text, 200)}" if r.final_text else "")
        )
    more = len(records) - SESSIONS_SHOWN
    if more > 0:
        lines.append(f"({more} older; `rio session --list` shows all)")
    return "".join(f"{line}\n" for line in lines)


def prompt_section(project: Path, run_id: str = "") -> str:
    notes = index(memory_dir(project))
    sessions = len(earlier_sessions(project, exclude=run_id))
    return (
        "## Project memory\n"
        f"/mnt/memory keeps notes for {project} across sessions, and /mnt/memory/sessions "
        f"lists the {sessions} earlier runs here. Read a note before redoing work it covers. "
        "Write /mnt/memory/NAME.md to keep what a later session should know (how to build "
        "and test, decisions, pitfalls); a write replaces the note, an empty write deletes it.\n"
        + (f"Notes:\n{notes}" if notes else "No notes yet.\n")
    )


def setup(rio: ExtensionAPI) -> None:
    def read(parts: list[str], _trailing_slash: bool, ctx: ExtensionContext) -> str:
        project = project_root(ctx.cwd)
        directory = memory_dir(project)
        if not parts:
            return "index\nsessions\n" + "".join(f"{p.name}\n" for p in _notes(directory))
        if parts == ["index"]:
            return index(directory)
        if parts == ["sessions"]:
            return sessions_text(earlier_sessions(project, exclude=ctx.run_id))
        if len(parts) == 1 and NAME_RE.fullmatch(parts[0]):
            note = directory / parts[0]
            if note.is_file():
                return note.read_text(encoding="utf-8", errors="replace")
        raise FileNotFoundError(f"No such note: /mnt/memory/{'/'.join(parts)}")

    def write(parts: list[str], payload: str, ctx: ExtensionContext) -> str:
        if len(parts) != 1 or parts[0] in ("index", "sessions"):
            raise PermissionError(f"Not writable: /mnt/memory/{'/'.join(parts)}")
        return write_note(memory_dir(project_root(ctx.cwd)), parts[0], payload) + "\n"

    def before_run(event: BeforeRunEvent, ctx: ExtensionContext) -> BeforeRunResult | None:
        if event.iteration:
            return None  # the system prompt already has it
        return BeforeRunResult(append_system=prompt_section(project_root(event.cwd), ctx.run_id))

    rio.register_vfs(
        "memory",
        description="project notes kept across sessions: index, sessions, NAME.md "
        "(write replaces, empty write deletes)",
        read=read,
        write=write,
    )
    rio.on("before_run", before_run)
