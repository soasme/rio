"""Host commands behind ``/cmd/``, following Inferno's ``cmd(3)`` device.

Reading ``/cmd/clone`` reserves a command directory ``/cmd/n/``. Writing
``exec <command>`` to ``/cmd/n/ctl`` starts it in its own process group in the
workspace (``dir <path>`` first to change directory, ``kill`` to stop it).
``data`` and ``stderr`` return the command's output once it exits, ``wait``
blocks until it exits and returns ``pid user sys real 'status'``, and
``status`` returns ``cmd/n opens state wdir arg0``. Output is kept under
``<out>/cmd-<n>.{out,err}``; commands are killed when the MCP server closes.
"""

from __future__ import annotations

import os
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
from rio.shellenv import EnvPolicy, filter_env, load_env_policy
from rio.tools import MAX_OUTPUT_BYTES, MAX_TIMEOUT_S, truncate_middle

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext

MAX_CMD_TIMEOUT_S = MAX_TIMEOUT_S
MAX_CMD_OUTPUT_BYTES = MAX_OUTPUT_BYTES
CMD_FILES = ("ctl", "data", "stderr", "status", "wait")
CmdState = Literal["Open", "Execute", "Done"]


@dataclass
class CmdJobInfo:
    """Snapshot of one ``/cmd/n`` command directory."""

    n: str
    wdir: Path
    out_path: Path
    err_path: Path
    state: CmdState = "Open"
    command: str = ""
    pid: int = 0
    returncode: int | None = None
    exit_status: str = ""
    real_ms: int = 0

    @property
    def arg0(self) -> str:
        first = next(iter(self.command.split()), "")
        return first.rsplit("/", 1)[-1]

    def wait_line(self) -> str:
        """Inferno ``cmd(3)`` wait record: ``pid user sys real 'status'`` ('' is success)."""
        quoted = "'" + self.exit_status.replace("'", "''") + "'"
        return f"{self.pid} 0 0 {self.real_ms} {quoted}\n"

    def footer(self) -> str:
        if self.exit_status == "":
            return f"[exit 0, {self.real_ms / 1000:.1f}s]"
        return f"[{self.exit_status}, {self.real_ms / 1000:.1f}s]"


def _output(path: Path) -> str:
    return truncate_middle(path, MAX_CMD_OUTPUT_BYTES) if path.is_file() else ""


class _Job:
    def __init__(self, info: CmdJobInfo) -> None:
        self.info = info
        self.proc: subprocess.Popen[bytes] | None = None
        self.done = threading.Event()
        self.thread: threading.Thread | None = None
        self.killed = False


def _summarize_title(command: str, limit: int = 60) -> str:
    first = next((line.strip() for line in command.splitlines() if line.strip()), "")
    if len(first) > limit:
        return first[: limit - 3] + "..."
    return first or "cmd"


class CmdManager:
    """The ``/cmd`` device: one directory per command, numbered from 0."""

    def __init__(
        self,
        cwd: Path,
        out_dir: Path,
        env_policy: EnvPolicy | None = None,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        extensions: ExtensionRuntime | None = None,
        ext_ctx: ExtensionContext | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.out_dir = out_dir.resolve()
        self.env_policy = env_policy if env_policy is not None else load_env_policy()
        self.extensions = extensions
        self.ext_ctx = ext_ctx
        self._on_event = on_event
        self._instance_id = uuid.uuid4().hex[:8]
        self._lock = threading.Lock()
        self._jobs: dict[str, _Job] = {}
        self._closed = False

    def _emit(self, event: dict[str, Any]) -> None:
        if self._on_event is not None:
            with suppress(Exception):
                self._on_event(event)

    def _get(self, n: str) -> _Job:
        with self._lock:
            job = self._jobs.get(n)
        if job is None:
            raise FileNotFoundError(f"No such command: /cmd/{n}")
        return job

    def ids(self) -> list[str]:
        with self._lock:
            return sorted(self._jobs, key=int)

    def info(self, n: str) -> CmdJobInfo:
        job = self._get(n)
        with self._lock:
            return replace(job.info)

    def clone(self) -> str:
        """Reserve a new command directory and return its number."""
        with self._lock:
            if self._closed:
                raise OSError("Command device is closed")
            n = str(len(self._jobs))
            self._jobs[n] = _Job(
                CmdJobInfo(
                    n=n,
                    wdir=self.cwd,
                    out_path=self.out_dir / f"cmd-{n}.out",
                    err_path=self.out_dir / f"cmd-{n}.err",
                )
            )
        return n

    def ctl(self, n: str, message: str) -> None:
        """Apply ``ctl`` messages, one per line: ``dir <path>``, ``exec <command>``, ``kill``."""
        job = self._get(n)
        for line in message.splitlines():
            verb, _, arg = line.strip().partition(" ")
            arg = arg.strip()
            if not verb:
                continue
            if verb == "kill":
                self._kill(job)
            elif verb in ("dir", "exec") and job.info.state != "Open":
                raise PermissionError(f"/cmd/{n}: {verb} after exec")
            elif verb == "dir":
                wdir = (job.info.wdir / arg).resolve()
                if not wdir.is_relative_to(self.cwd):
                    raise PermissionError(f"Directory outside the workspace: {arg!r}")
                if not wdir.is_dir():
                    raise FileNotFoundError(f"No such directory: {arg!r}")
                job.info.wdir = wdir
            elif verb == "exec":
                if not arg:
                    raise ValueError("exec needs a command")
                self._exec(job, arg)
            else:
                raise ValueError(f"Unknown ctl message {verb!r}; expected dir, exec, or kill")

    def _exec(self, job: _Job, command: str) -> None:
        timeout_s = MAX_CMD_TIMEOUT_S
        if self.extensions is not None and self.ext_ctx is not None:
            from rio.extensions.types import BeforeCmdEvent

            checked = self.extensions.dispatch_before_cmd(
                BeforeCmdEvent(command=command, timeout_s=timeout_s), self.ext_ctx
            )
            command, timeout_s = checked.command, checked.timeout_s
            if not command.strip():
                raise ValueError("exec needs a command")
            if not (1 <= timeout_s <= MAX_CMD_TIMEOUT_S):
                raise ValueError(f"timeout_s must be an integer from 1 to {MAX_CMD_TIMEOUT_S}")
        info = job.info
        with self._lock:
            if self._closed:
                raise OSError("Command device is closed")
            ensure_private_dir(self.out_dir)
            out_file = info.out_path.open("wb")
            err_file = info.err_path.open("wb")
            started = time.monotonic()
            try:
                proc = subprocess.Popen(
                    ["bash", "-c", command],
                    cwd=info.wdir,
                    env=filter_env(os.environ, self.env_policy),
                    stdin=subprocess.DEVNULL,
                    stdout=out_file,
                    stderr=err_file,
                    start_new_session=True,
                )
            except Exception:
                out_file.close()
                err_file.close()
                raise
            job.proc = proc
            info.command, info.pid, info.state = command, proc.pid, "Execute"

        tool_call_id = f"rio-cmd-{self._instance_id}-{info.n}"
        self._emit(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": tool_call_id,
                "title": f"cmd: {_summarize_title(command)}",
                "kind": "execute",
                "status": "in_progress",
                "rawInput": {"command": command},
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
                err_file.close()
                with self._lock:
                    info.real_ms = int((time.monotonic() - started) * 1000)
                    info.returncode = proc.returncode
                    if job.killed:
                        info.exit_status = "killed"
                    elif timed_out:
                        info.exit_status = f"timeout after {timeout_s}s"
                    elif proc.returncode != 0:
                        info.exit_status = f"exit {proc.returncode}"
                    info.state = "Done"
                    final = replace(info)
                shown = _output(final.out_path) + _output(final.err_path)
                text = (shown.rstrip("\n") + "\n" if shown.strip() else "") + final.footer()
                self._emit(
                    {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": tool_call_id,
                        "status": "completed" if final.exit_status == "" else "failed",
                        "content": [{"type": "content", "content": {"type": "text", "text": text}}],
                        "rawOutput": {
                            "cmd": f"/cmd/{final.n}",
                            "status": final.exit_status,
                            "returncode": final.returncode,
                        },
                    }
                )
                # Waiters see the result now; best-effort after-hooks must not delay them.
                job.done.set()
                if self.extensions is not None and self.ext_ctx is not None:
                    from rio.extensions.types import AfterCmdEvent

                    self.extensions.dispatch_after_cmd(
                        AfterCmdEvent(
                            job_id=final.n,
                            command=final.command,
                            status="exited" if final.exit_status == "" else final.exit_status,
                            returncode=final.returncode,
                            out_path=final.out_path,
                        ),
                        self.ext_ctx,
                    )

        job.thread = threading.Thread(target=_monitor, name=f"rio-cmd-{info.n}", daemon=True)
        job.thread.start()

    def _kill(self, job: _Job) -> None:
        with self._lock:
            if job.proc is None or job.info.state == "Done":
                return
            job.killed = True
            kill_process_group(job.proc)
        job.done.wait(timeout=5)

    def _await(self, n: str, name: str, scope: CallScope | None) -> CmdJobInfo:
        job = self._get(n)
        if job.info.state == "Open":
            raise OSError(f"/cmd/{n}/{name}: command not started (write 'exec <command>' to ctl)")
        wait_event(job.done, scope, f"/cmd/{n}/{name}")
        return self.info(n)

    def data(self, n: str, scope: CallScope | None = None) -> str:
        """The command's stdout, once it exits."""
        return _output(self._await(n, "data", scope).out_path)

    def stderr(self, n: str, scope: CallScope | None = None) -> str:
        """The command's stderr, once it exits."""
        return _output(self._await(n, "stderr", scope).err_path)

    def wait(self, n: str, scope: CallScope | None = None) -> str:
        return self._await(n, "wait", scope).wait_line()

    def status(self, n: str) -> str:
        info = self.info(n)
        return f"cmd/{n} 0 {info.state} {info.wdir} {info.arg0}\n"

    def close(self) -> None:
        """Kill all running command process groups and wait for monitor threads to exit."""
        with self._lock:
            self._closed = True
            jobs = list(self._jobs.values())
            for job in jobs:
                if job.proc is not None and job.info.state != "Done":
                    job.killed = True
                    kill_process_group(job.proc)
        for job in jobs:
            if job.thread is not None:
                job.thread.join(timeout=5)
