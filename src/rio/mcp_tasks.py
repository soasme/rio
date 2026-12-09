"""MCP Tasks extension (``io.modelcontextprotocol/tasks``, 2026-07-28).

Supports server-directed asynchronous task handles for long-running ``tools/call``
requests, plus ``tasks/get`` and ``tasks/cancel``.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
MAX_RETAINED_TASKS = 256
TaskStatus = Literal["working", "completed", "failed", "cancelled"]


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def client_supports_tasks(params: dict[str, Any]) -> bool:
    """Whether the caller declared ``io.modelcontextprotocol/tasks`` on this request."""
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return False
    caps = meta.get("io.modelcontextprotocol/clientCapabilities")
    if not isinstance(caps, dict):
        return False
    extensions = caps.get("extensions")
    return isinstance(extensions, dict) and TASKS_EXTENSION in extensions


@dataclass
class TaskRecord:
    """Internal durable state of one MCP task."""

    task_id: str
    created_at: str
    last_updated_at: str
    status: TaskStatus = "working"
    ttl_ms: int | None = 300_000
    poll_interval_ms: int = 100
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "taskId": self.task_id,
            "status": self.status,
            "createdAt": self.created_at,
            "lastUpdatedAt": self.last_updated_at,
            "ttlMs": self.ttl_ms,
            "pollIntervalMs": self.poll_interval_ms,
        }

    def create_result(self) -> dict[str, Any]:
        return {"resultType": "task", **self.summary()}

    def detailed(self) -> dict[str, Any]:
        payload = {"resultType": "complete", **self.summary()}
        if self.status == "completed" and self.result is not None:
            payload["result"] = self.result
        elif self.status == "failed" and self.error is not None:
            payload["error"] = self.error
        return payload


class TaskManager:
    """Thread-safe lifecycle manager for asynchronous MCP tasks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskRecord] = {}
        self._finished_at: dict[str, float] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._threads: list[threading.Thread] = []

    def _prune_locked(self) -> None:
        self._threads = [t for t in self._threads if t.is_alive()]
        now = time.monotonic()
        expired = [
            tid
            for tid, finished in self._finished_at.items()
            if (rec := self._tasks.get(tid)) is not None
            and rec.ttl_ms is not None
            and (now - finished) * 1000.0 >= rec.ttl_ms
        ]
        for tid in expired:
            self._tasks.pop(tid, None)
            self._finished_at.pop(tid, None)
            self._cancels.pop(tid, None)
        while len(self._tasks) >= MAX_RETAINED_TASKS:
            terminal = [tid for tid, rec in self._tasks.items() if rec.status in TERMINAL_STATUSES]
            if not terminal:
                break
            oldest = terminal[0]
            self._tasks.pop(oldest, None)
            self._finished_at.pop(oldest, None)
            self._cancels.pop(oldest, None)

    def create(
        self,
        work: Callable[[threading.Event], dict[str, Any]],
        *,
        ttl_ms: int | None = 300_000,
        poll_interval_ms: int = 100,
    ) -> dict[str, Any]:
        """Start ``work`` asynchronously and return a ``CreateTaskResult``."""
        task_id = uuid.uuid4().hex
        now = _now_iso()
        record = TaskRecord(
            task_id=task_id,
            status="working",
            created_at=now,
            last_updated_at=now,
            ttl_ms=ttl_ms,
            poll_interval_ms=poll_interval_ms,
        )
        cancel_event = threading.Event()
        with self._lock:
            self._prune_locked()
            self._tasks[task_id] = record
            self._cancels[task_id] = cancel_event

        def _runner() -> None:
            try:
                outcome = work(cancel_event)
            except Exception as exc:
                with self._lock:
                    current = self._tasks.get(task_id)
                    if current is not None and current.status not in TERMINAL_STATUSES:
                        current.status = "failed"
                        current.error = {"code": -32603, "message": str(exc) or "Task failed"}
                        current.last_updated_at = _now_iso()
                        self._finished_at[task_id] = time.monotonic()
                return
            with self._lock:
                current = self._tasks.get(task_id)
                if current is None or current.status in TERMINAL_STATUSES:
                    return
                if cancel_event.is_set():
                    current.status = "cancelled"
                    current.last_updated_at = _now_iso()
                else:
                    current.status = "completed"
                    current.result = outcome
                    current.last_updated_at = _now_iso()
                self._finished_at[task_id] = time.monotonic()

        thread = threading.Thread(target=_runner, name=f"rio-mcp-task-{task_id[:8]}", daemon=True)
        with self._lock:
            self._threads.append(thread)
        thread.start()
        return record.create_result()

    def get(self, task_id: str) -> dict[str, Any] | None:
        """Return a ``GetTaskResult`` for ``task_id``, or ``None`` if unknown."""
        with self._lock:
            self._prune_locked()
            record = self._tasks.get(task_id)
            return record.detailed() if record is not None else None

    def cancel(self, task_id: str) -> bool:
        """Cooperatively cancel ``task_id``; terminal tasks stay unchanged."""
        with self._lock:
            record = self._tasks.get(task_id)
            if record is None:
                return False
            self._cancels[task_id].set()
            if record.status not in TERMINAL_STATUSES:
                record.status = "cancelled"
                record.last_updated_at = _now_iso()
                self._finished_at[task_id] = time.monotonic()
            return True

    def close(self) -> None:
        """Cancel all active tasks and wait briefly for worker threads to exit."""
        with self._lock:
            for event in self._cancels.values():
                event.set()
            for tid, record in self._tasks.items():
                if record.status not in TERMINAL_STATUSES:
                    record.status = "cancelled"
                    record.last_updated_at = _now_iso()
                    self._finished_at[tid] = time.monotonic()
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=2)
