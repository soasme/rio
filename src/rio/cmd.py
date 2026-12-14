"""Host commands behind ``/cmd/``, following Inferno's ``cmd(3)`` device.

Reading ``/cmd/clone`` reserves a command directory ``/cmd/n/``. Writing
``exec <command>`` to ``/cmd/n/ctl`` starts it in its own process group in the
workspace (``dir <path>`` first to change directory, ``kill`` to stop it).
``data`` and ``stderr`` return the command's output once it exits, ``wait``
blocks until it exits and returns ``pid user sys real 'status'``, and
``status`` returns ``cmd/n opens state wdir arg0``. Output is kept under
``<out>/cmd-<n>.{out,err}``; commands are killed when the MCP server closes.

Writing ``notify`` to ``ctl`` (Rio's addition) streams the command into the run's
inbox: new output lines arrive as events about once a second, and a last event
with ``"end": true`` in its data marks the exit, so the model can keep working
and read results as they come.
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
    from rio.extensions.types import CmdHandle, ExtensionContext

MAX_CMD_TIMEOUT_S = MAX_TIMEOUT_S
MAX_CMD_OUTPUT_BYTES = MAX_OUTPUT_BYTES
CMD_FILES = ("ctl", "data", "stderr", "status", "wait")
CmdState = Literal["Open", "Execute", "Done"]
NOTIFY_INTERVAL_S = 1.0
NOTIFY_MAX_LINES = 50
NOTIFY_MAX_CHARS = 4000
Notify = Callable[[str, str, dict[str, Any]], object]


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


class _SubprocessHandle:
    """Default local-host ``CmdHandle`` wrapping a subprocess in its own process group."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc

    @property
    def pid(self) -> int:
        return self._proc.pid

    def wait(self, timeout_s: float | None = None) -> int:
        return self._proc.wait(timeout=timeout_s)

    def kill(self) -> None:
        kill_process_group(self._proc)


class _Job:
    def __init__(self, info: CmdJobInfo) -> None:
        self.info = info
        self.handle: CmdHandle | None = None
        self.done = threading.Event()
        self.thread: threading.Thread | None = None
        self.killed = False
        self.notify = False
        self.watcher: threading.Thread | None = None


class _Tail:
    """Read whole new lines from a growing output file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.offset = 0
        self.partial = b""

    def read(self, *, final: bool) -> list[str]:
        try:
            with self.path.open("rb") as f:
                f.seek(self.offset)
                chunk = f.read()
        except OSError:
            chunk = b""
        self.offset += len(chunk)
        data = self.partial + chunk
        *complete, self.partial = data.split(b"\n")
        if final and self.partial:
            complete.append(self.partial)
            self.partial = b""
        return [line.decode("utf-8", errors="replace") for line in complete]


def _batch(lines: list[str]) -> str:
    shown = lines[:NOTIFY_MAX_LINES]
    body = "\n".join(shown)
    if len(body) > NOTIFY_MAX_CHARS:
        body = body[: NOTIFY_MAX_CHARS - 3] + "..."
    more = len(lines) - len(shown)
    return f"{body}\n[{more} more lines in data]" if more else body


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
        notify: Notify | None = None,
        scratch_dir: Path | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.out_dir = out_dir.resolve()
        self.scratch_dir: Path | None = scratch_dir.resolve() if scratch_dir is not None else None
        self.env_policy = env_policy if env_policy is not None else load_env_policy()
        self.extensions = extensions
        self.ext_ctx = ext_ctx
        self._on_event = on_event
        self._notify = notify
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
        """Apply ``ctl`` messages, one per line: ``dir``, ``exec``, ``kill``, ``notify``."""
        job = self._get(n)
        for line in message.splitlines():
            verb, _, arg = line.strip().partition(" ")
            arg = arg.strip()
            if not verb:
                continue
            if verb == "kill":
                self._kill(job)
            elif verb == "notify":
                self._start_notify(job)
            elif verb in ("dir", "exec") and job.info.state != "Open":
                raise PermissionError(f"/cmd/{n}: {verb} after exec")
            elif verb == "dir":
                wdir = (job.info.wdir / arg).resolve()
                if not wdir.is_relative_to(self.cwd):
                    raise PermissionError(f"Directory outside the workspace: {arg!r}")
                rel_dir = "" if wdir == self.cwd else wdir.relative_to(self.cwd).as_posix()
                backend = self.extensions.backend() if self.extensions is not None else None
                if backend is not None and self.ext_ctx is not None:
                    if backend.cmd is not None and backend.cmd.is_dir is not None:
                        exists = backend.cmd.is_dir(rel_dir, self.ext_ctx)
                    elif backend.workspace is not None and backend.workspace.is_dir is not None:
                        exists = backend.workspace.is_dir(rel_dir, self.ext_ctx)
                    elif backend.workspace is not None:
                        try:
                            backend.workspace.list_dir(rel_dir, self.ext_ctx)
                            exists = True
                        except OSError:
                            exists = False
                    else:
                        exists = wdir.is_dir()
                else:
                    exists = wdir.is_dir()
                if not exists:
                    raise FileNotFoundError(f"No such directory: {arg!r}")
                job.info.wdir = wdir
            elif verb == "exec":
                if not arg:
                    raise ValueError("exec needs a command")
                self._exec(job, arg)
            else:
                raise ValueError(
                    f"Unknown ctl message {verb!r}; expected dir, exec, kill, or notify"
                )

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
        backend = self.extensions.backend() if self.extensions is not None else None
        raw_env = (
            backend.env(self.ext_ctx)
            if backend is not None and backend.env is not None and self.ext_ctx is not None
            else os.environ
        )
        filtered_env = filter_env(raw_env, self.env_policy)
        if self.scratch_dir is not None and (backend is None or backend.env is None):
            filtered_env["RIO_SCRATCH"] = str(self.scratch_dir)
        rel_cwd = "" if info.wdir == self.cwd else info.wdir.relative_to(self.cwd).as_posix()
        out_file: Any = None
        err_file: Any = None
        with self._lock:
            if self._closed:
                raise OSError("Command device is closed")
            ensure_private_dir(self.out_dir)
            started = time.monotonic()
            if backend is not None and backend.cmd is not None and self.ext_ctx is not None:
                from rio.extensions.types import CmdStartRequest

                handle: CmdHandle = backend.cmd.start(
                    CmdStartRequest(
                        command=command,
                        cwd=info.wdir,
                        rel_cwd=rel_cwd,
                        env=filtered_env,
                        timeout_s=timeout_s,
                        out_path=info.out_path,
                        err_path=info.err_path,
                    ),
                    self.ext_ctx,
                )
            else:
                out_file = info.out_path.open("wb")
                err_file = info.err_path.open("wb")
                try:
                    proc = subprocess.Popen(
                        ["bash", "-c", command],
                        cwd=info.wdir,
                        env=filtered_env,
                        stdin=subprocess.DEVNULL,
                        stdout=out_file,
                        stderr=err_file,
                        start_new_session=True,
                    )
                except Exception:
                    out_file.close()
                    err_file.close()
                    raise
                handle = _SubprocessHandle(proc)
            job.handle = handle
            info.command, info.pid, info.state = command, handle.pid, "Execute"
        if job.notify:
            self._watch(job)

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
            rc: int | None = None
            try:
                try:
                    rc = handle.wait(timeout_s)
                except (TimeoutError, subprocess.TimeoutExpired):
                    timed_out = True
                    with suppress(Exception):
                        handle.kill()
                    with suppress(Exception):
                        rc = handle.wait(5)
                except Exception:
                    rc = 1
            finally:
                if out_file is not None:
                    out_file.close()
                if err_file is not None:
                    err_file.close()
                with self._lock:
                    info.real_ms = int((time.monotonic() - started) * 1000)
                    info.returncode = rc
                    if job.killed:
                        info.exit_status = "killed"
                    elif timed_out:
                        info.exit_status = f"timeout after {timeout_s}s"
                    elif rc != 0:
                        info.exit_status = f"exit {rc}"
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

    def _start_notify(self, job: _Job) -> None:
        if self._notify is None:
            raise OSError(f"/cmd/{job.info.n}: notify needs a run inbox")
        with self._lock:
            if job.info.state == "Done":
                raise PermissionError(f"/cmd/{job.info.n}: notify after exit")
            if job.notify:
                return
            job.notify = True
            running = job.info.state == "Execute"
        if running:
            self._watch(job)

    def _watch(self, job: _Job) -> None:
        job.watcher = threading.Thread(
            target=self._stream, args=(job,), name=f"rio-cmd-notify-{job.info.n}", daemon=True
        )
        job.watcher.start()

    def _stream(self, job: _Job) -> None:
        """Push new output lines about once a second, then one ``end`` event."""
        assert self._notify is not None
        n = job.info.n
        sender = f"cmd/{n}"
        tails = {"stdout": _Tail(job.info.out_path), "stderr": _Tail(job.info.err_path)}
        while True:
            finished = job.done.wait(NOTIFY_INTERVAL_S)
            for stream, tail in tails.items():
                lines = tail.read(final=finished)
                if lines:
                    with suppress(Exception):
                        self._notify(sender, _batch(lines), {"cmd": n, "stream": stream})
            if finished:
                break
        final = self.info(n)
        status = final.exit_status or "exit 0"
        body = f"{status} after {final.real_ms / 1000:.1f}s: {_summarize_title(final.command)}"
        with suppress(Exception):
            self._notify(
                sender,
                body,
                {"cmd": n, "end": True, "status": status, "returncode": final.returncode},
            )

    def _kill(self, job: _Job) -> None:
        with self._lock:
            if job.handle is None or job.info.state == "Done":
                return
            job.killed = True
            with suppress(Exception):
                job.handle.kill()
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
                if job.handle is not None and job.info.state != "Done":
                    job.killed = True
                    with suppress(Exception):
                        job.handle.kill()
        for job in jobs:
            if job.thread is not None:
                job.thread.join(timeout=5)
            if job.watcher is not None:
                job.watcher.join(timeout=5)
