"""Asynchronous command jobs behind ``/rio/cmd/`` for Small Python's ``open()``.

Writing a command to ``/rio/cmd`` submits an async request and immediately
returns a job path (``/rio/cmd/0001``). Each job runs in its own process group,
streams combined stdout and stderr to ``<out>/cmd-NNNN.txt``, enforces its own
timeout, and is cleaned up when the MCP server closes.
"""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from rio.hooks import HookRunner, load_hooks
from rio.shellenv import EnvPolicy, filter_env, load_env_policy

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext

DEFAULT_CMD_TIMEOUT_S = 120
MAX_CMD_TIMEOUT_S = 86_400
MAX_CMD_OUTPUT_BYTES = 40_000
TERMINAL_CMD_STATUSES = frozenset({"exited", "killed", "cancelled"})
CmdPhase = Literal["running", "exited", "killed", "cancelled"]


class CmdJobInfo(BaseModel):
    """Snapshot of one submitted asynchronous command job."""

    job_id: str
    command: str
    timeout_s: int
    out_path: Path
    status: CmdPhase = "running"
    returncode: int | None = None
    seconds: float | None = None

    def status_line(self) -> str:
        if self.status == "running":
            return "running"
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
    if not path.is_file():
        return ""
    size = path.stat().st_size
    with path.open("rb") as file:
        if size <= limit:
            return file.read().decode("utf-8", errors="replace")
        head = file.read(limit // 2)
        file.seek(size - limit // 2)
        tail = file.read()
    note = f"\n[{size - limit} bytes omitted; full output: {path}]\n"
    return head.decode("utf-8", errors="replace") + note + tail.decode("utf-8", errors="replace")


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    with suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


class _RunningJob:
    def __init__(self, info: CmdJobInfo, proc: subprocess.Popen[bytes]) -> None:
        self.info = info
        self.proc = proc
        self.done = threading.Event()
        self.thread: threading.Thread | None = None


def _summarize_title(command: str, limit: int = 60) -> str:
    first = next((line.strip() for line in command.splitlines() if line.strip()), "")
    if len(first) > limit:
        return first[: limit - 3] + "..."
    return first or "cmd"


class CmdManager:
    """Lifecycle manager for asynchronous ``/rio/cmd/<id>`` background jobs."""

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
        self.hooks = hooks if hooks is not None else HookRunner(load_hooks(), cwd=self.cwd)
        self.extensions = extensions
        self.ext_ctx = ext_ctx
        self._on_event = on_event
        self._instance_id = uuid.uuid4().hex[:8]
        self._lock = threading.Lock()
        self._next_id = 0
        self._jobs: dict[str, _RunningJob] = {}
        self._closed = False

    def _emit(self, event: dict[str, Any]) -> None:
        if self._on_event is not None:
            with suppress(Exception):
                self._on_event(event)

    def submit(self, command: str, timeout_s: int = DEFAULT_CMD_TIMEOUT_S) -> str:
        """Start ``command`` asynchronously and return its virtual path ``/rio/cmd/<id>``."""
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
        self.hooks.check("pre_cmd", {"command": command, "timeout_s": timeout_s}, cwd=self.cwd)
        with self._lock:
            if self._closed:
                raise OSError("Command manager is closed")
            self._next_id += 1
            job_id = f"{self._next_id:04d}"
            self.out_dir.mkdir(parents=True, exist_ok=True)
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
            )
            running = _RunningJob(info, proc)
            self._jobs[job_id] = running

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
                    _kill_group(proc)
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
                    final_info = running.info.model_copy()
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
                            "job": f"/rio/cmd/{final_info.job_id}",
                            "status": final_info.status,
                            "returncode": final_info.returncode,
                        },
                    }
                )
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
                running.done.set()

        thread = threading.Thread(target=_monitor, name=f"rio-cmd-{job_id}", daemon=True)
        running.thread = thread
        thread.start()
        return f"/rio/cmd/{job_id}"

    def _get(self, job_id: str) -> _RunningJob:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise FileNotFoundError(f"Unknown command job: /rio/cmd/{job_id}")
            return job

    def list_jobs(self) -> list[CmdJobInfo]:
        with self._lock:
            return [job.info.model_copy() for _, job in sorted(self._jobs.items())]

    def status(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            return job.info.status_line() + "\n"

    def summary(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            info = job.info.model_copy()
        return (
            f"job: /rio/cmd/{info.job_id}\n"
            f"status: {info.status_line()}\n"
            f"command: {info.command}\n"
            f"output_file: {info.out_path}\n"
            f"files: status, output, wait, ctl\n"
        )

    def output(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            info = job.info.model_copy()
        shown = _truncate_output(info.out_path)
        return (shown.rstrip("\n") + "\n" if shown.strip() else "") + info.footer() + "\n"

    def wait(self, job_id: str) -> str:
        job = self._get(job_id)
        job.done.wait()
        return self.output(job_id)

    def cancel(self, job_id: str) -> str:
        job = self._get(job_id)
        with self._lock:
            if job.info.status not in TERMINAL_CMD_STATUSES:
                job.info.status = "cancelled"
                _kill_group(job.proc)
            status = job.info.status_line()
        job.done.wait(timeout=5)
        return status + "\n"

    def close(self) -> None:
        """Kill all running command process groups and wait for monitor threads to exit."""
        with self._lock:
            self._closed = True
            jobs = list(self._jobs.values())
            for job in jobs:
                if job.info.status not in TERMINAL_CMD_STATUSES:
                    job.info.status = "cancelled"
                    _kill_group(job.proc)
        for job in jobs:
            if job.thread is not None:
                job.thread.join(timeout=5)
