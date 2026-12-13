"""rio-waste-check: record each run's calls and point out the work it wasted.

While a run works, each ``python`` call (its code, whether it failed, how long it
took, and a digest of its output) and each finished ``/cmd`` job is appended to
``calls.jsonl`` in the run directory. Agent CLIs keep their transcripts to
themselves and Rio writes ``events.jsonl`` only for ``--format json``; this file
is there for every run.

``rio ext run waste-check [RUN]`` reads it and names what a run could have skipped:
the same code run again for the same result, a file read again and again while
nothing changed it, errors in a row, and a command that kept failing. With no
RUN it checks the latest run in the current directory. Enable with
``"extensions": ["rio_waste_check"]``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rio.api import runs_dir
from rio.extensions import (
    AfterCmdEvent,
    AfterPythonEvent,
    BeforePythonEvent,
    ExtensionAPI,
    ExtensionContext,
)
from rio.sessions import list_sessions, validate_run_id
from rio_waste_check.rules import streak, unchanged_reads

EXTENSION_API_VERSION = 1
__version__ = "0.1.0"
CALLS_FILE = "calls.jsonl"
MAX_CODE_CHARS = 4000
SESSIONS_SCANNED = 200
REREADS = 3  # reads of an unchanged file before it is named
STREAK = 3  # errors in a row before they are named
FAILED_RUNS = 3  # failures of one command before it is named
# open("path"), open("path", "mode"): a literal path, as the model writes most reads
# what differs between two calls with the same result: the status line's seconds, and
# the file a long output is kept in
_ELAPSED = re.compile(r"(\[exit [^,\]]*), [0-9.]+s\]|(full output: )\S+\]")
_OPEN = re.compile(r"""open\(\s*(['"])([^'"\n]+)\1\s*(?:,\s*(['"])([rwaxbt+]*)\3\s*)?[,)]""")


@dataclass
class Call:
    """One ``python`` call, as recorded."""

    n: int
    code: str
    error: bool
    seconds: float
    output: str  # a digest: two calls with the same one got the same result


@dataclass
class Cmd:
    """One finished ``/cmd`` job, as recorded."""

    command: str
    status: str
    returncode: int | None


def append(run_dir: Path, entry: dict[str, Any]) -> None:
    """Add one line to the run's ``calls.jsonl`` (``0600``, never through a symlink)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(run_dir / CALLS_FILE, flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def load(run_dir: Path) -> tuple[list[Call], list[Cmd]]:
    calls: list[Call] = []
    cmds: list[Cmd] = []
    try:
        lines = (run_dir / CALLS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return calls, cmds
    for line in lines:
        try:
            e = json.loads(line)
            if e.get("kind") == "python":
                calls.append(
                    Call(
                        int(e["n"]),
                        str(e["code"]),
                        bool(e["error"]),
                        float(e["seconds"]),
                        str(e["output"]),
                    )
                )
            elif e.get("kind") == "cmd":
                rc = e.get("returncode")
                cmds.append(
                    Cmd(str(e["command"]), str(e["status"]), rc if isinstance(rc, int) else None)
                )
        except (ValueError, KeyError, TypeError, AttributeError):
            continue  # a torn or foreign line
    return calls, cmds


def files(code: str) -> tuple[set[str], set[str]]:
    """The literal paths ``code`` opens to read, and to write."""
    reads: set[str] = set()
    writes: set[str] = set()
    for m in _OPEN.finditer(code):
        path, mode = m.group(2), m.group(4) or "r"
        if path.startswith(("/dev/", "/cmd/", "/net/", "/mnt/", "/env/", "/tmp/")):
            continue  # services and scratch, not the project's files
        if "r" in mode or "+" in mode:
            reads.add(path)
        if any(c in mode for c in "wax+"):
            writes.add(path)
    return reads, writes


def _calls(ns: list[int]) -> str:
    return ", ".join(map(str, ns[:-1])) + f" and {ns[-1]}" if len(ns) > 1 else str(ns[0])


def _first_line(code: str) -> str:
    line = next((x.strip() for x in code.splitlines() if x.strip()), "")
    return line if len(line) <= 60 else line[:57] + "..."


def findings(calls: list[Call], cmds: list[Cmd]) -> list[str]:
    """What the run could have skipped, most wasteful first."""
    out: list[str] = []
    same: dict[tuple[str, str], list[int]] = defaultdict(list)
    for c in calls:
        if not c.error:
            same[(c.code.strip(), c.output)].append(c.n)
    for (code, _), ns in same.items():
        if len(ns) > 1:
            out.append(
                f"Calls {_calls(ns)} ran the same code for the same result: {_first_line(code)}"
            )

    count: dict[str, int] = defaultdict(int)
    seen: dict[str, list[int]] = defaultdict(list)
    worst: dict[str, list[int]] = {}
    for c in calls:
        reads, writes = files(c.code)
        for path in reads | writes:
            count[path] = unchanged_reads(count[path], path in reads, path in writes)
            seen[path] = [*seen[path], c.n] if count[path] else []
            if count[path] >= REREADS and len(seen[path]) > len(worst.get(path, [])):
                worst[path] = seen[path]
    for path, ns in worst.items():
        out.append(f"Read {path} {len(ns)} times while nothing changed it (calls {_calls(ns)})")

    run = 0
    longest: list[int] = []
    current: list[int] = []
    for c in calls:
        run = streak(run, c.error)
        current = [*current, c.n] if run else []
        if run >= STREAK and len(current) > len(longest):
            longest = current
    if longest:
        out.append(f"{len(longest)} errors in a row (calls {longest[0]} to {longest[-1]})")

    failed: dict[str, int] = defaultdict(int)
    for cmd in cmds:
        if cmd.returncode not in (0, None) or cmd.status not in ("exited", ""):
            failed[cmd.command] += 1
    for command, times in failed.items():
        if times >= FAILED_RUNS:
            out.append(f"`{command}` failed {times} times")
    return out


def report(run_id: str, calls: list[Call], cmds: list[Cmd]) -> str:
    errors = sum(c.error for c in calls)
    spent = sum(c.seconds for c in calls)
    head = (
        f"Run {run_id[:8]}: {len(calls)} python calls ({errors} failed, {spent:.1f}s), "
        f"{len(cmds)} commands"
    )
    slowest = max(calls, key=lambda c: c.seconds, default=None)
    if slowest is not None and slowest.seconds >= 30:
        head += f"; slowest: call {slowest.n}, {slowest.seconds:.1f}s"
    found = findings(calls, cmds)
    body = (
        "".join(f"- {f}\n" for f in found)
        if found
        else "Nothing wasted that rio-waste-check sees.\n"
    )
    return f"{head}\n{body}"


def latest(cwd: Path, root: Path) -> Path | None:
    """The newest run in ``cwd`` that recorded calls."""
    for record in list_sessions(root, limit=SESSIONS_SCANNED):
        if (
            record.cwd
            and Path(record.cwd).resolve() == cwd.resolve()
            and (record.run_dir / CALLS_FILE).is_file()
        ):
            return record.run_dir
    return None


def waste_check(argv: list[str], ctx: ExtensionContext) -> int:
    """``rio ext run waste-check [RUN]``."""
    root = runs_dir()
    if len(argv) > 1:
        print("usage: rio ext run waste-check [RUN]")
        return 2
    if argv:
        try:
            run_dir = root / validate_run_id(argv[0])
        except ValueError as exc:
            print(exc)
            return 2
        if not (run_dir / CALLS_FILE).is_file():
            print(f"No calls recorded for {argv[0]}: was rio_waste_check enabled for that run?")
            return 1
    else:
        found = latest(ctx.cwd, root)
        if found is None:
            print(f"No run in {ctx.cwd} recorded calls: enable rio_waste_check, then run.")
            return 1
        run_dir = found
    calls, cmds = load(run_dir)
    print(report(run_dir.name, calls, cmds), end="")
    return 0


def setup(rio: ExtensionAPI) -> None:
    started: dict[tuple[Path, int], float] = {}
    lock = threading.Lock()

    def before(event: BeforePythonEvent, ctx: ExtensionContext) -> None:
        with lock:
            started[(ctx.run_dir, event.call_num)] = time.monotonic()

    def after(event: AfterPythonEvent, ctx: ExtensionContext) -> None:
        with lock:
            start = started.pop((ctx.run_dir, event.call_num), None)
        seconds = round(time.monotonic() - start, 3) if start is not None else 0.0
        # an exception in the code is still a result the tool returned: the status line says
        status = event.output.rstrip().rsplit("\n", 1)[-1]
        result = _ELAPSED.sub(lambda m: (m.group(1) or m.group(2)) + "]", event.output)
        digest = hashlib.sha256(result.encode()).hexdigest()[:16]
        entry = {
            "kind": "python",
            "n": event.call_num,
            "code": event.code[:MAX_CODE_CHARS],
            "error": event.is_error or not status.startswith("[exit 0,"),
            "seconds": seconds,
            "output": digest,
        }
        with contextlib.suppress(OSError):  # a waste check is never worth failing the call
            append(ctx.run_dir, entry)

    def after_cmd(event: AfterCmdEvent, ctx: ExtensionContext) -> None:
        entry = {
            "kind": "cmd",
            "command": event.command,
            "status": event.status,
            "returncode": event.returncode,
        }
        with contextlib.suppress(OSError):
            append(ctx.run_dir, entry)

    rio.on("before_python", before)
    rio.on("after_python", after)
    rio.on("after_cmd", after_cmd)
    rio.register_command("waste-check", waste_check, description="Point out the work a run wasted")
