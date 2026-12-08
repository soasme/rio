"""Shared low-level utilities: user config loading, process cleanup, private I/O, launch files."""

from __future__ import annotations

import json
import os
import signal
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any


def load_user_config(home: Path | None = None) -> dict[str, Any]:
    """Read user-owned ``~/.rio/config.json`` as a dict; never reads from a repo."""
    rio_home = home or (Path.home() / ".rio")
    path = rio_home / "config.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def kill_process_group(proc: subprocess.Popen[Any]) -> None:
    """Terminate ``proc`` and its entire POSIX process group."""
    with suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


def append_private_jsonl(path: Path, payload: dict[str, Any]) -> None:
    """Atomically append one JSON line to a ``0600`` file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


@contextmanager
def stage_launch_files(files: Mapping[Path, str]) -> Iterator[None]:
    """Write temporary launch files and always restore or remove them on exit."""
    saved = {path: path.read_bytes() if path.exists() else None for path in files}
    try:
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        yield
    finally:
        for path, old in saved.items():
            if old is None:
                path.unlink(missing_ok=True)
                with suppress(OSError):
                    path.parent.rmdir()
            else:
                path.write_bytes(old)
