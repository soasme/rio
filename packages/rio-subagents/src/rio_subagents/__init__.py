"""rio-subagents: start subagents from codemode and keep working while they run.

A Rio extension that mounts ``/mnt/subagents``, shaped like Inferno ``cmd(3)``:

- ``/mnt/subagents/clone`` reserves ``n``; write ``ctl`` lines to it (``r+``) to start one.
- ``/mnt/subagents/n/ctl`` takes ``agent NAME``, ``model NAME``, ``thinking LEVEL``,
  ``verify CMD``, then ``run TASK`` (the rest of the message is the task);
  later ``steer MESSAGE`` or ``kill``.
- ``/mnt/subagents/n/status`` is ``subagents/n phase agent model run_id seconds exit``.
- ``/mnt/subagents/n/result`` is the subagent's final reply once it has ended.

Each subagent is a full ``rio run`` with its own run directory, so the user can
follow it (``rio session RUN``) or steer it (``rio steer --run RUN``). Nothing
blocks: when a subagent ends, one message from ``subagents/n`` reaches the
parent's inbox. Every verb goes through ``rio_subagents.lifecycle``, whose
contracts and protocol (``specs/subagents.py``) Tanny checks. Enable with
``"extensions": ["rio_subagents"]``.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import rio
from rio.agents import AGENT_SPECS, THINKING_LABELS
from rio.api import RunResult, runs_dir
from rio.extensions import ExtensionAPI, ExtensionContext, SessionShutdownEvent
from rio_subagents.lifecycle import Phase, Verb, ended, may, may_start

EXTENSION_API_VERSION = 1
__version__ = "0.1.0"
MAX_RUNNING = 8
MAX_DEPTH = 2
SHUTDOWN_WAIT_S = 10.0
NOTE_CHARS = 300
_FILES = ("ctl", "result", "status")
_SETTINGS = ("agent", "model", "thinking", "verify")

Runner = Callable[..., RunResult]


def lineage_dir() -> Path:
    """Where each subagent's parent and depth are recorded, by run id."""
    return runs_dir().parent / "subagents"


def depth_of(run_id: str) -> int:
    """0 for a run nobody started from ``/mnt/subagents``."""
    try:
        data = json.loads((lineage_dir() / f"{run_id}.json").read_text(encoding="utf-8"))
        return int(data["depth"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def final_text(events: list[dict[str, Any]]) -> str:
    """The last reply text in a ``--format json`` event stream."""
    text = ""
    for event in events:
        if event.get("type") in ("rio.run", "rio.stdout"):
            continue
        for key in ("result", "response", "text"):
            value = event.get(key)
            if isinstance(value, str) and value.strip():
                text = value
                break
        item = event.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            value = item.get("text")
            if isinstance(value, str) and value.strip():
                text = value
    return text


@dataclass
class Job:
    """One subagent: its settings, then its run."""

    n: int
    settings: dict[str, str] = field(default_factory=dict)
    task: str = ""
    phase: Phase = "open"
    run_id: str = ""
    returncode: int | None = None
    result: str = ""
    started: float = 0.0
    ended: float = 0.0
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def seconds(self, now: float) -> float:
        if not self.started:
            return 0.0
        return (self.ended or now) - self.started


def _refuse(job: Job, verb: Verb) -> PermissionError:
    reasons = {
        "set": "has started; settings cannot change",
        "run": "has already run",
        "steer": "is not running",
        "kill": "has ended",
        "result": "has not ended; its result comes when it does",
    }
    return PermissionError(f"subagents/{job.n} {reasons.get(verb, 'refuses ' + verb)}")


class Pool:
    """The subagents of one session."""

    def __init__(self, runner: Runner | None = None) -> None:
        self._runner = runner if runner is not None else rio.run
        self._lock = threading.Lock()
        self._jobs: dict[int, Job] = {}

    def _get(self, n: str) -> Job:
        with self._lock:
            job = self._jobs.get(int(n)) if n.isdigit() else None
        if job is None:
            raise FileNotFoundError(f"No such subagent: /mnt/subagents/{n}")
        return job

    def names(self) -> list[int]:
        with self._lock:
            return sorted(self._jobs)

    def clone(self) -> int:
        with self._lock:
            n = max(self._jobs, default=-1) + 1
            self._jobs[n] = Job(n)
            return n

    def drop(self, n: int) -> None:
        """Forget ``n`` if it never started (a clone whose ``ctl`` failed)."""
        with self._lock:
            job = self._jobs.get(n)
            if job is not None and may(job.phase, "drop"):
                job.phase = "dropped"
                del self._jobs[n]

    def ctl(self, n: str, message: str, ctx: ExtensionContext) -> str:
        job = self._get(n)
        lines = message.split("\n")
        for i, line in enumerate(lines):
            verb, _, arg = line.strip().partition(" ")
            arg = arg.strip()
            if not verb:
                continue
            if verb in _SETTINGS:
                self._set(job, verb, arg)
            elif verb == "run":
                task = "\n".join([line.strip()[4:], *lines[i + 1 :]]).strip()
                self._start(job, task, ctx)
                break
            elif verb == "steer":
                self._steer(job, "\n".join([arg, *lines[i + 1 :]]).strip())
                break
            elif verb == "kill":
                if not may(job.phase, "kill"):
                    raise _refuse(job, "kill")
                job.cancel.set()
            else:
                raise ValueError(
                    f"Unknown ctl message {verb!r}; expected agent, model, thinking, verify, "
                    "run, steer, or kill"
                )
        return str(job.n)

    def _set(self, job: Job, key: str, value: str) -> None:
        if not may(job.phase, "set"):
            raise _refuse(job, "set")
        if not value:
            raise ValueError(f"{key} needs a value")
        if key == "agent" and value not in AGENT_SPECS:
            raise ValueError(f"Unknown agent {value!r}; expected one of {sorted(AGENT_SPECS)}")
        if key == "thinking" and value not in THINKING_LABELS:
            raise ValueError(f"Unknown thinking level {value!r}; expected {list(THINKING_LABELS)}")
        job.settings[key] = value

    def _start(self, job: Job, task: str, ctx: ExtensionContext) -> None:
        if not task:
            raise ValueError("run needs a task")
        parent_depth = depth_of(ctx.run_id)
        with self._lock:
            if not may(job.phase, "run"):
                raise _refuse(job, "run")
            running = sum(j.phase == "running" for j in self._jobs.values())
            if not may_start(running, MAX_RUNNING, parent_depth, MAX_DEPTH):
                if parent_depth >= MAX_DEPTH:
                    raise PermissionError(
                        f"Subagents may nest {MAX_DEPTH} deep; this one would be {parent_depth + 1}"
                    )
                raise PermissionError(
                    f"{running} subagents are running; the limit is {MAX_RUNNING}"
                )
            job.task = task
            job.run_id = uuid.uuid4().hex
            job.phase = "running"
            job.started = time.time()
        record = {"parent": ctx.run_id, "depth": parent_depth + 1, "n": job.n}
        lineage = lineage_dir()
        lineage.mkdir(parents=True, exist_ok=True)
        (lineage / f"{job.run_id}.json").write_text(json.dumps(record), encoding="utf-8")
        job.thread = threading.Thread(target=self._run, args=(job, ctx), daemon=True)
        job.thread.start()

    def _run(self, job: Job, ctx: ExtensionContext) -> None:
        try:
            result = self._runner(
                job.task,
                agent=job.settings.get("agent"),
                model=job.settings.get("model"),
                thinking=job.settings.get("thinking"),
                verify=job.settings.get("verify"),
                cwd=ctx.cwd,
                output_format="json",
                run_id=job.run_id,
                cancel=job.cancel,
            )
            code, text = result.returncode, final_text(result.events)
        except Exception as exc:  # report every failure to the parent
            code, text = 1, f"rio-subagents: {exc}"
        with self._lock:
            job.returncode = code
            job.result = text
            job.ended = time.time()
            job.phase = "killed" if ended(job.cancel.is_set()) == "killed" else "done"
        summary = " ".join(text.split())[:NOTE_CHARS] or "(no reply)"
        ctx.steer(
            f"{job.phase}, exit {code} after {job.seconds(job.ended):.1f}s: {summary}",
            sender=f"subagents/{job.n}",
            priority="normal",
            data={"subagent": job.n, "end": True, "run_id": job.run_id, "returncode": code},
        )

    def _steer(self, job: Job, body: str) -> None:
        if not may(job.phase, "steer"):
            raise _refuse(job, "steer")
        if not body:
            raise ValueError("steer needs a message")
        if not rio.steer(job.run_id, body, source="system", sender="parent"):
            raise PermissionError(f"subagents/{job.n} is not accepting messages yet; retry")

    def status(self, n: str) -> str:
        job = self._get(n)
        settings = job.settings
        code = "-" if job.returncode is None else str(job.returncode)
        return (
            f"subagents/{job.n} {job.phase.capitalize()} {settings.get('agent', 'claude')} "
            f"{settings.get('model', '-')} {job.run_id or '-'} "
            f"{job.seconds(time.time()):.1f} {code}\n"
        )

    def result(self, n: str) -> str:
        job = self._get(n)
        if not may(job.phase, "result"):
            raise _refuse(job, "result")
        return job.result

    def close(self) -> None:
        """Stop every subagent and wait briefly for them to end."""
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel.set()
        deadline = time.monotonic() + SHUTDOWN_WAIT_S
        for job in jobs:
            if job.thread is not None:
                job.thread.join(max(0.0, deadline - time.monotonic()))


def mount(rio_api: ExtensionAPI, pool: Pool) -> None:
    """Mount ``pool`` at ``/mnt/subagents`` and stop it with the session."""

    def read(parts: list[str], _trailing_slash: bool, _ctx: ExtensionContext) -> str:
        if not parts:
            return "clone\n" + "".join(f"{n}/\n" for n in pool.names())
        if parts == ["clone"]:
            return f"{pool.clone()}\n"
        if len(parts) == 1:
            pool.status(parts[0])  # raises if there is no such subagent
            return "".join(f"{name}\n" for name in _FILES)
        if len(parts) == 2:
            n, name = parts
            if name == "status":
                return pool.status(n)
            if name == "result":
                return pool.result(n)
            if name == "ctl":
                pool.status(n)
                return f"{n}\n"
        raise FileNotFoundError(f"No such path: /mnt/subagents/{'/'.join(parts)}")

    def write(parts: list[str], payload: str, ctx: ExtensionContext) -> str:
        if parts == ["clone"]:
            n = pool.clone()
            try:
                return pool.ctl(str(n), payload, ctx) + "\n"
            except Exception:
                pool.drop(n)  # a failed clone leaves nothing behind
                raise
        if len(parts) == 2 and parts[1] == "ctl":
            return pool.ctl(parts[0], payload, ctx) + "\n"
        raise PermissionError(f"Not writable: /mnt/subagents/{'/'.join(parts)}")

    def shutdown(_event: SessionShutdownEvent, _ctx: ExtensionContext) -> None:
        with suppress(Exception):
            pool.close()

    rio_api.register_vfs(
        "subagents",
        description="subagents: clone, n/ctl (agent model thinking verify run steer kill), "
        "n/status, n/result; endings arrive in the inbox",
        read=read,
        write=write,
    )
    rio_api.on("session_shutdown", shutdown)


def setup(rio_api: ExtensionAPI) -> None:
    mount(rio_api, Pool())
