"""Rio's one tool: run a bash command with a model-chosen timeout."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 86_400
MAX_OUTPUT_BYTES = 40_000

BASH = {
    "name": "bash",
    "description": (
        "Run a bash command in the working directory. Returns combined stdout and stderr and "
        "the exit code; the process group is killed after timeout_s seconds (default 120). "
        "Long output shows its head and tail with the path of the full output. For a job that "
        "should keep running, start it detached and log to a file: "
        "nohup CMD > LOG 2>&1 &  then read LOG later."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "command": {"type": "string"},
            "timeout_s": {"type": "integer", "description": "seconds before the command is killed"},
        },
        "required": ["command"],
        "additionalProperties": False,
    },
}


def call(args: dict[str, Any], cwd: Path, out: Path) -> tuple[str, bool]:
    """Validate and run one bash call; returns the result text and whether it is an error."""
    command = args.get("command")
    if not isinstance(command, str):
        return "bash: command must be a string; the command was not run", True
    timeout = args.get("timeout_s", DEFAULT_TIMEOUT_S)
    if (
        not isinstance(timeout, int)
        or isinstance(timeout, bool)
        or not 1 <= timeout <= MAX_TIMEOUT_S
    ):
        return f"bash: timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}; not run", True
    return bash(command, timeout, cwd, out), False


def bash(command: str, timeout: int, cwd: Path, out: Path) -> str:
    """Run one command in its own process group; the full output stays in ``out``."""
    started = time.monotonic()
    killed = False
    with out.open("wb") as file:
        process = subprocess.Popen(
            ["bash", "-c", command],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.wait(timeout)
        except subprocess.TimeoutExpired:
            killed = True
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    seconds = time.monotonic() - started
    status = (
        f"[killed after {timeout}s timeout]"
        if killed
        else f"[exit {process.returncode}, {seconds:.1f}s]"
    )
    shown = truncate_middle(out, MAX_OUTPUT_BYTES)
    return (shown.rstrip("\n") + "\n" if shown.strip() else "") + status


def truncate_middle(path: Path, limit: int) -> str:
    """Return the file, or its head and tail with the omitted byte count and path."""
    size = path.stat().st_size
    with path.open("rb") as file:
        if size <= limit:
            return file.read().decode("utf-8", errors="replace")
        head = file.read(limit // 2)
        file.seek(size - limit // 2)
        tail = file.read()
    note = f"\n[{size - limit} bytes omitted; full output: {path}]\n"
    return head.decode("utf-8", errors="replace") + note + tail.decode("utf-8", errors="replace")
