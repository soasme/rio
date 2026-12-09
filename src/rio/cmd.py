"""Asynchronous command jobs behind ``/cmd/`` for Small Python's ``open()``.

Writing a command to ``/cmd`` submits an async request and immediately
returns a job path (``/cmd/0001``). Each job runs in its own process group,
streams combined stdout and stderr to ``<out>/cmd-NNNN.txt``, enforces its own
timeout, and is cleaned up when the MCP server closes.
"""

from __future__ import annotations

import ast
import getpass
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from rio._util import CallScope, ensure_private_dir, kill_process_group, wait_event
from rio.hooks import HookRunner
from rio.shellenv import EnvPolicy, filter_env, load_env_policy
from rio.tools import DEFAULT_TIMEOUT_S, MAX_OUTPUT_BYTES, MAX_TIMEOUT_S, truncate_middle

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext

DEFAULT_CMD_TIMEOUT_S = DEFAULT_TIMEOUT_S
MAX_CMD_TIMEOUT_S = MAX_TIMEOUT_S
MAX_CMD_OUTPUT_BYTES = MAX_OUTPUT_BYTES
TERMINAL_CMD_STATUSES = frozenset({"exited", "killed", "cancelled"})
CmdPhase = Literal["running", "stopped", "exited", "killed", "cancelled"]
PLAN9_STATES: dict[CmdPhase, str] = {
    "running": "Running",
    "stopped": "Stopped",
    "exited": "Exited",
    "killed": "Killed",
    "cancelled": "Cancelled",
}
PROC_NOTES: dict[str, signal.Signals] = {
    "interrupt": signal.SIGINT,
    "int": signal.SIGINT,
    "hangup": signal.SIGHUP,
    "hup": signal.SIGHUP,
    "kill": signal.SIGKILL,
    "terminate": signal.SIGTERM,
    "term": signal.SIGTERM,
    "alarm": signal.SIGALRM,
    "stop": signal.SIGSTOP,
    "cont": signal.SIGCONT,
    "usr1": signal.SIGUSR1,
    "usr2": signal.SIGUSR2,
}
PROC_CTL_COMMANDS = frozenset(
    {"stop", "start", "waitstop", "kill", "killgrp", "interrupt", "terminate", "hangup"}
)


def _current_user() -> str:
    try:
        return getpass.getuser() or "rio"
    except (KeyError, OSError):
        return "rio"


@dataclass
class CmdJobInfo:
    """Snapshot of one submitted asynchronous command job."""

    job_id: str
    command: str
    timeout_s: int
    out_path: Path
    pid: int = 0
    pgid: int = 0
    status: CmdPhase = "running"
    returncode: int | None = None
    seconds: float | None = None

    def proc_name(self) -> str:
        first = next((tok for tok in self.command.strip().split() if tok), "cmd")
        base = first.rsplit("/", 1)[-1]
        cleaned = "".join(ch for ch in base if ch.isprintable() and not ch.isspace())
        return (cleaned or "cmd")[:27]

    def status_line(self) -> str:
        if self.status == "running":
            return "running"
        if self.status == "stopped":
            return "stopped"
        if self.status == "exited":
            elapsed = f"{self.seconds:.1f}s" if self.seconds is not None else "0.0s"
            return f"exited {self.returncode} ({elapsed})"
        if self.status == "killed":
            return f"killed ({self.timeout_s}s timeout)"
        return "cancelled"

    def footer(self) -> str:
        if self.status == "exited":
            elapsed = f"{self.seconds:.1f}s" if self.seconds is not None else "0.0s"
            return f"[exit {self.returncode}, {elapsed}]"
        if self.status == "killed":
            return f"[killed after {self.timeout_s}s timeout]"
        if self.status == "cancelled":
            return "[cancelled]"
        if self.status == "stopped":
            return "[stopped]"
        return "[running]"


def parse_cmd_request(payload: str) -> tuple[str, int]:
    """Parse a command request: plain shell string, or JSON / Python dict with timeout_s."""
    text = payload.strip()
    if not text:
        raise ValueError("Command request must not be empty")
    if text.startswith("{") and text.endswith("}"):
        parsed: Any = None
        try:
            parsed = json.loads(text)
        except ValueError:
            with suppress(SyntaxError, ValueError):
                parsed = ast.literal_eval(text)
        if isinstance(parsed, dict):
            cmd = parsed.get("command")
            if not isinstance(cmd, str) or not cmd.strip():
                raise ValueError("command must be a nonempty string")
            timeout = parsed.get("timeout_s", DEFAULT_CMD_TIMEOUT_S)
            if (
                not isinstance(timeout, int)
                or isinstance(timeout, bool)
                or not (1 <= timeout <= MAX_CMD_TIMEOUT_S)
            ):
                raise ValueError(f"timeout_s must be an integer from 1 to {MAX_CMD_TIMEOUT_S}")
            return cmd, timeout
    return text, DEFAULT_CMD_TIMEOUT_S


def _truncate_output(path: Path, limit: int = MAX_CMD_OUTPUT_BYTES) -> str:
    return truncate_middle(path, limit) if path.is_file() else ""


class _RunningJob:
    def __init__(self, info: CmdJobInfo, proc: subprocess.Popen[bytes], started: float) -> None:
        self.info = info
        self.proc = proc
        self.started = started
        self.done = threading.Event()
        self.stopped = threading.Event()
        self.notes: list[str] = []
        self.thread: threading.Thread | None = None


def _summarize_title(command: str, limit: int = 60) -> str:
    first = next((line.strip() for line in command.splitlines() if line.strip()), "")
    if len(first) > limit:
        return first[: limit - 3] + "..."
    return first or "cmd"


class CmdManager:
    """Lifecycle manager for asynchronous ``/cmd/<id>`` background jobs."""

    def __init__(
        self,
        cwd: Path,
        out_dir: Path,
        env_policy: EnvPolicy | None = None,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        hooks: HookRunner | None = None,
        extensions: ExtensionRuntime | None = None,
        ext_ctx: ExtensionContext | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.out_dir = out_dir.resolve()
        self.env_policy = env_policy if env_policy is not None else load_env_policy()
        self.hooks = hooks
        self.extensions = extensions
        self.ext_ctx = ext_ctx
        self._on_event = on_event
        self._instance_id = uuid.uuid4().hex[:8]
        self._lock = threading.Lock()
        self._next_id = 0
        self._jobs: dict[str, _RunningJob] = {}
        self._by_pid: dict[int, _RunningJob] = {}
        self._closed = False

    def _emit(self, event: dict[str, Any]) -> None:
        if self._on_event is not None:
            with suppress(Exception):
                self._on_event(event)

    def submit(self, command: str, timeout_s: int = DEFAULT_CMD_TIMEOUT_S) -> str:
        """Start ``command`` asynchronously and return its virtual path ``/cmd/<id>``."""
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a nonempty string")
        if (
            not isinstance(timeout_s, int)
            or isinstance(timeout_s, bool)
            or not (1 <= timeout_s <= MAX_CMD_TIMEOUT_S)
        ):
            raise ValueError(f"timeout_s must be an integer from 1 to {MAX_CMD_TIMEOUT_S}")
        if self.extensions is not None and self.ext_ctx is not None:
            from rio.extensions.types import BeforeCmdEvent

            checked = self.extensions.dispatch_before_cmd(
                BeforeCmdEvent(command=command, timeout_s=timeout_s),
                self.ext_ctx,
            )
            command, timeout_s = checked.command, checked.timeout_s
            if not command.strip():
                raise ValueError("command must be a nonempty string")
            if not (1 <= timeout_s <= MAX_CMD_TIMEOUT_S):
                raise ValueError(f"timeout_s must be an integer from 1 to {MAX_CMD_TIMEOUT_S}")
        if self.hooks is not None:
            self.hooks.check("pre_cmd", {"command": command, "timeout_s": timeout_s}, cwd=self.cwd)
        with self._lock:
            if self._closed:
                raise OSError("Command manager is closed")
            self._next_id += 1
            job_id = f"{self._next_id:04d}"
            ensure_private_dir(self.out_dir)
            out_path = self.out_dir / f"cmd-{job_id}.txt"
            out_file = out_path.open("wb")
            started = time.monotonic()
            try:
                proc = subprocess.Popen(
                    ["bash", "-c", command],
                    cwd=self.cwd,
                    env=filter_env(os.environ, self.env_policy),
                    stdin=subprocess.DEVNULL,
                    stdout=out_file,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except Exception:
                out_file.close()
                raise
            info = CmdJobInfo(
                job_id=job_id,
                command=command,
                timeout_s=timeout_s,
                out_path=out_path,
                pid=proc.pid,
                pgid=proc.pid,
            )
            running = _RunningJob(info, proc, started)
            self._jobs[job_id] = running
            self._by_pid[proc.pid] = running

        tool_call_id = f"rio-cmd-{self._instance_id}-{job_id}"
        self._emit(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": tool_call_id,
                "title": f"cmd: {_summarize_title(command)}",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"command": command, "timeout_s": timeout_s},
            }
        )

        def _monitor() -> None:
            timed_out = False
            try:
                try:
                    proc.wait(timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    kill_process_group(proc)
                    proc.wait()
            finally:
                out_file.close()
                elapsed = time.monotonic() - started
                with self._lock:
                    if running.info.status not in TERMINAL_CMD_STATUSES:
                        running.info.seconds = elapsed
                        if timed_out:
                            running.info.status = "killed"
                        else:
                            running.info.status = "exited"
                            running.info.returncode = proc.returncode
                    final_info = replace(running.info)
                shown = _truncate_output(final_info.out_path)
                out_text = (
                    (shown.rstrip("\n") + "\n" if shown.strip() else "")
                    + final_info.footer()
                    + "\n"
                )
                self._emit(
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": tool_call_id,
                        "status": (
                            "completed"
                            if final_info.status == "exited" and final_info.returncode == 0
                            else "failed"
                        ),
                        "content": [
                            {"type": "content", "content": {"type": "text", "text": out_text}}
                        ],
                        "rawOutput": {
                            "job": f"/cmd/{final_info.job_id}",
                            "status": final_info.status,
                            "returncode": final_info.returncode,
                        },
                    }
                )
                # Waiters see the result now; best-effort after-hooks must not delay them.
                running.stopped.set()
                running.done.set()
                if self.extensions is not None and self.ext_ctx is not None:
                    from rio.extensions.types import AfterCmdEvent

                    self.extensions.dispatch_after_cmd(
                        AfterCmdEvent(
                            job_id=final_info.job_id,
                            command=final_info.command,
                            status=final_info.status,
                            returncode=final_info.returncode,
                            out_path=final_info.out_path,
                        ),
                        self.ext_ctx,
                    )
                if self.hooks is not None:
                    self.hooks.run(
                        "post_cmd",
                        {
                            "job_id": final_info.job_id,
                            "command": final_info.command,
                            "status": final_info.status,
                            "returncode": final_info.returncode,
                        },
                        cwd=self.cwd,
                    )

        thread = threading.Thread(target=_monitor, name=f"rio-cmd-{job_id}", daemon=True)
        running.thread = thread
        thread.start()
        return f"/cmd/{job_id}"

    def _get(self, job_id: str) -> _RunningJob:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise FileNotFoundError(f"Unknown command job: /cmd/{job_id}")
            return job

    def _get_by_pid(self, pid: int) -> _RunningJob:
        with self._lock:
            job = self._by_pid.get(pid)
            if job is None:
                raise FileNotFoundError(f"Unknown process: /proc/{pid}")
            return job

    def list_jobs(self) -> list[CmdJobInfo]:
        with self._lock:
            return [replace(job.info) for _, job in sorted(self._jobs.items())]

    def status(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            return job.info.status_line() + "\n"

    def summary(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            info = replace(job.info)
        return (
            f"job: /cmd/{info.job_id}\n"
            f"pid: {info.pid}\n"
            f"proc: /proc/{info.pid}/\n"
            f"status: {info.status_line()}\n"
            f"command: {info.command}\n"
            f"output_file: {info.out_path}\n"
            f"files: status, output, wait, ctl\n"
        )

    def output(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            info = replace(job.info)
        shown = _truncate_output(info.out_path)
        return (shown.rstrip("\n") + "\n" if shown.strip() else "") + info.footer() + "\n"

    def wait(self, job_id: str, scope: CallScope | None = None) -> str:
        job = self._get(job_id)
        wait_event(job.done, scope, f"/cmd/{job_id}/wait")
        return self.output(job_id)

    def cancel(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            if job.info.status not in TERMINAL_CMD_STATUSES:
                job.info.status = "cancelled"
                kill_process_group(job.proc)
                job.stopped.set()
            status = job.info.status_line()
        job.done.wait(timeout=5)
        return status + "\n"

    # -------------------------------------------------------------------------
    # Plan 9 proc(3) interface (/proc/<pid>/...)
    # -------------------------------------------------------------------------

    def _elapsed_ms_locked(self, job: _RunningJob) -> int:
        seconds = (
            job.info.seconds
            if job.info.seconds is not None
            else max(0.0, time.monotonic() - job.started)
        )
        return int(seconds * 1000)

    def proc_list(self) -> list[tuple[CmdJobInfo, int]]:
        with self._lock:
            return [
                (replace(job.info), self._elapsed_ms_locked(job))
                for _, job in sorted(self._by_pid.items())
            ]

    def proc_status(self, pid: int) -> str:
        job = self._get_by_pid(pid)
        with self._lock:
            info = replace(job.info)
            elapsed_ms = self._elapsed_ms_locked(job)
        user = _current_user()
        state = PLAN9_STATES[info.status]
        return (
            f"{info.proc_name()} {user} {state} {elapsed_ms} "
            f"{info.timeout_s * 1000} {info.pgid} {info.job_id}\n"
        )

    def proc_args(self, pid: int) -> str:
        job = self._get_by_pid(pid)
        with self._lock:
            return job.info.command + "\n"

    def proc_cwd(self, pid: int) -> str:
        self._get_by_pid(pid)
        return str(self.cwd) + "\n"

    def proc_fd(self, pid: int) -> str:
        job = self._get_by_pid(pid)
        with self._lock:
            out_path = job.info.out_path
        return f"0 r {os.devnull}\n1 w {out_path}\n2 w {out_path}\n"

    def proc_output(self, pid: int) -> str:
        job = self._get_by_pid(pid)
        return self.output(job.info.job_id)

    def proc_notes(self, pid: int) -> str:
        job = self._get_by_pid(pid)
        with self._lock:
            return "\n".join(job.notes) + ("\n" if job.notes else "")

    def proc_wait(self, pid: int, scope: CallScope | None = None) -> str:
        job = self._get_by_pid(pid)
        wait_event(job.done, scope, f"/proc/{pid}/wait")
        with self._lock:
            info = replace(job.info)
            elapsed_ms = self._elapsed_ms_locked(job)
        if info.status == "exited" and info.returncode == 0:
            msg = ""
        elif info.status == "exited":
            msg = f"exit {info.returncode}"
        elif info.status == "killed":
            msg = "killed: timeout"
        else:
            msg = "killed"
        return f"{info.pid} {elapsed_ms} '{msg}'\n"

    def proc_ctl(self, pid: int, command: str, scope: CallScope | None = None) -> str:
        verb = command.strip().lower()
        if verb not in PROC_CTL_COMMANDS:
            valid = ", ".join(sorted(PROC_CTL_COMMANDS))
            raise ValueError(f"Unknown proc ctl command {command!r}; expected one of: {valid}")
        job = self._get_by_pid(pid)
        if verb in ("kill", "killgrp"):
            with self._lock:
                if job.info.status not in TERMINAL_CMD_STATUSES:
                    job.info.status = "cancelled"
                    kill_process_group(job.proc)
                    job.stopped.set()
                state = PLAN9_STATES[job.info.status]
            job.done.wait(timeout=5)
            return state + "\n"
        if verb in ("interrupt", "terminate", "hangup"):
            return self.proc_note(pid, verb, group=True)
        if verb == "waitstop":
            wait_event(job.stopped, scope, f"/proc/{pid}/ctl waitstop")
            with self._lock:
                return PLAN9_STATES[job.info.status] + "\n"
        with self._lock:
            if job.info.status in TERMINAL_CMD_STATUSES:
                raise ProcessLookupError(f"Process {pid} has already exited")
            if verb == "stop":
                with suppress(ProcessLookupError, OSError):
                    os.killpg(job.info.pgid, signal.SIGSTOP)
                job.info.status = "stopped"
                job.stopped.set()
            else:  # start
                with suppress(ProcessLookupError, OSError):
                    os.killpg(job.info.pgid, signal.SIGCONT)
                job.info.status = "running"
                job.stopped.clear()
            return PLAN9_STATES[job.info.status] + "\n"

    def proc_note(self, pid: int, note: str, *, group: bool = False) -> str:
        clean = note.strip().lower()
        sig = PROC_NOTES.get(clean)
        if sig is None:
            valid = ", ".join(sorted(PROC_NOTES))
            raise ValueError(f"Unknown note {note!r}; expected one of: {valid}")
        job = self._get_by_pid(pid)
        should_wait = False
        with self._lock:
            if job.info.status in TERMINAL_CMD_STATUSES:
                raise ProcessLookupError(f"Process {pid} has already exited")
            with suppress(ProcessLookupError, OSError):
                if group:
                    os.killpg(job.info.pgid, sig)
                else:
                    os.kill(job.info.pid, sig)
            if sig == signal.SIGSTOP:
                job.info.status = "stopped"
                job.stopped.set()
            elif sig == signal.SIGCONT:
                job.info.status = "running"
                job.stopped.clear()
            elif sig == signal.SIGKILL:
                job.info.status = "cancelled"
                job.stopped.set()
                should_wait = True
            job.notes.append(clean)
            if len(job.notes) > 64:
                del job.notes[:-64]
            target = f"pgrp {job.info.pgid}" if group else f"pid {job.info.pid}"
        if should_wait:
            job.done.wait(timeout=5)
        return f"posted {clean} to {target}\n"

    def close(self) -> None:
        """Kill all running command process groups and wait for monitor threads to exit."""
        with self._lock:
            self._closed = True
            jobs = list(self._jobs.values())
            for job in jobs:
                if job.info.status not in TERMINAL_CMD_STATUSES:
                    job.info.status = "cancelled"
                kill_process_group(job.proc)
                job.stopped.set()
        for job in jobs:
            if job.thread is not None:
                job.thread.join(timeout=5)
