"""Completion gate: a run is done only when the user's verify command passes.

After the agent CLI exits 0, ``rio run --verify CMD`` runs ``CMD`` in the project.
On failure Rio sends its output back as the next message of the same agent
session, up to ``MAX_FIXES`` times, so the agent cannot claim done while the
checks fail.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

from rio._util import ensure_private_dir, kill_process_group, write_private_bytes

MAX_FIXES = 3
VERIFY_TIMEOUT_S = 1800
TAIL_CHARS = 4000


@dataclass
class VerifyResult:
    """Exit code and combined stdout/stderr of one verify command."""

    returncode: int
    output: str

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run_verify(command: str, cwd: Path, out_file: Path) -> VerifyResult:
    """Run ``command`` with ``/bin/sh`` in ``cwd``; keep its full output in ``out_file``."""
    proc = subprocess.Popen(
        ["/bin/sh", "-c", command],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        raw, _ = proc.communicate(timeout=VERIFY_TIMEOUT_S)
        code = proc.returncode
        output = raw.decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        kill_process_group(proc)
        raw, _ = proc.communicate()
        code = 124
        output = raw.decode("utf-8", errors="replace")
        output += f"\n[killed after {VERIFY_TIMEOUT_S}s timeout]\n"
    ensure_private_dir(out_file.parent)
    write_private_bytes(out_file, output.encode("utf-8"))
    return VerifyResult(returncode=code, output=output)


def feedback(command: str, result: VerifyResult, fix: int) -> str:
    """The message that sends a failed check back to the agent."""
    tail = result.output[-TAIL_CHARS:]
    cut = "[earlier output omitted]\n" if len(result.output) > TAIL_CHARS else ""
    return (
        f"The task is not done: the verify command `{command}` failed with exit code "
        f"{result.returncode}. Fix the cause and reply when it passes "
        f"(fix {fix} of {MAX_FIXES}).\n\n```\n{cut}{tail.rstrip()}\n```"
    )
