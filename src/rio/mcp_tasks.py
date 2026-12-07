"""MCP Tasks extension (``io.modelcontextprotocol/tasks``, 2026-07-28).

Supports server-directed asynchronous task handles for long-running ``tools/call``
requests, plus ``tasks/get``, ``tasks/cancel``, and ``tasks/update``.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
TaskStatus = Literal["working", "input_required", "completed", "failed", "cancelled"]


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


class TaskRecord(BaseModel):
    """Internal durable state of one MCP task."""

    task_id: str
    status: TaskStatus = "working"
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: int | None = 300_000
    poll_interval_ms: int = 100
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    def summary(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "taskId": self.task_id,
            "status": self.status,
            "createdAt": self.created_at,
            "lastUpdatedAt": self.last_updated_at,
            "ttlMs": self.ttl_ms,
            "pollIntervalMs": self.poll_interval_ms,
        }
        if self.status_message is not None:
            payload["statusMessage"] = self.status_message
        return payload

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
        self._cancels: dict[str, threading.Event] = {}
        self._threads: list[threading.Thread] = []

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
            self._tasks[task_id] = record
            self._cancels[task_id] = cancel_event

        def _runner() -> None:
            try:
                outcome = work(cancel_event)
            except Exception as exc:
                with self._lock:
                    current = self._tasks[task_id]
                    if current.status not in TERMINAL_STATUSES:
                        current.status = "failed"
                        current.error = {"code": -32603, "message": str(exc) or "Task failed"}
                        current.last_updated_at = _now_iso()
                return
            with self._lock:
                current = self._tasks[task_id]
                if current.status in TERMINAL_STATUSES:
                    return
                if cancel_event.is_set():
                    current.status = "cancelled"
                    current.last_updated_at = _now_iso()
                else:
                    current.status = "completed"
                    current.result = outcome
                    current.last_updated_at = _now_iso()

        thread = threading.Thread(target=_runner, name=f"rio-mcp-task-{task_id[:8]}", daemon=True)
        with self._lock:
            self._threads.append(thread)
        thread.start()
        return record.create_result()

    def get(self, task_id: str) -> dict[str, Any] | None:
        """Return a ``GetTaskResult`` for ``task_id``, or ``None`` if unknown."""
        with self._lock:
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
            return True

    def is_input_required(self, task_id: str) -> bool:
        with self._lock:
            record = self._tasks.get(task_id)
            return record is not None and record.status == "input_required"

    def close(self) -> None:
        """Cancel all active tasks and wait briefly for worker threads to exit."""
        with self._lock:
            for event in self._cancels.values():
                event.set()
            for record in self._tasks.values():
                if record.status not in TERMINAL_STATUSES:
                    record.status = "cancelled"
                    record.last_updated_at = _now_iso()
            threads = list(self._threads)
        for thread in threads:
            thread.join(timeout=2)
