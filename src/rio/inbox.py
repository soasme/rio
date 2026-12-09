"""Steering and event inbox protocol (v1) for Rio agents.

Unifies three asynchronous event sources into one ordered inbox per running
``rio mcp`` server:

1. **MCP server notifications** pushed live from connected stdio / Streamable
   HTTP MCP servers (``source="mcp"``, ``kind="mcp_notification"``).
2. **Human steering** sent via ``rio steer`` or ACP ``rio/steer`` /
   ``session/steer`` (``source="human"``, ``kind="steer"``).
3. **Peer agent steering** sent from another agent via ``/mnt/inbox`` or
   ``rio steer --source agent`` (``source="agent"``, ``kind="steer"``).

Events written from external processes append NDJSON lines to a private
``0600`` ``inbox.jsonl`` inside ``~/.rio/runs/<run_id>/``. Active runs register
``run.json`` while alive and remove it on close.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args

from rio._util import (
    _O_NOFOLLOW,
    append_private_jsonl,
    ensure_private_dir,
    load_user_config,
    write_private_bytes,
)

PROTOCOL_VERSION = 1
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_EVENT_BODY_CHARS = 16_384
MAX_INBOX_READ_BYTES = 2 * 1024 * 1024
MAX_INBOX_EVENTS = 2000
DEFAULT_WAIT_TIMEOUT_S = 30
MAX_WAIT_TIMEOUT_S = 300

EventSource = Literal["human", "agent", "mcp", "system"]
EventKind = Literal["steer", "notify", "mcp_notification"]
EventPriority = Literal["normal", "high", "interrupt"]

_VALID_SOURCES = frozenset(get_args(EventSource))
_VALID_KINDS = frozenset(get_args(EventKind))
_VALID_PRIORITIES = frozenset(get_args(EventPriority))


@dataclass
class SteerPayload:
    """Validated steering payload shared across CLI, VFS, MCP, and ACP entrypoints."""

    source: EventSource
    kind: EventKind
    sender: str
    priority: EventPriority
    body: str
    data: dict[str, Any] = field(default_factory=dict)


def parse_steer_params(
    params: dict[str, Any],
    *,
    default_source: EventSource = "human",
    strict_enums: bool = True,
) -> SteerPayload:
    """Validate and normalize a steering/notification params dictionary."""
    raw_body = params.get("body") if isinstance(params.get("body"), str) else params.get("message")
    if not isinstance(raw_body, str) or not raw_body.strip() or "\x00" in raw_body:
        raise ValueError("body or message must be a nonempty string.")
    raw_source = params.get("source", default_source)
    if raw_source not in _VALID_SOURCES or (strict_enums and raw_source == "mcp"):
        if strict_enums:
            raise ValueError(f"Invalid steer source: {raw_source!r}.")
        raw_source = default_source
    source: EventSource = raw_source
    raw_kind = params.get("kind", "steer")
    if raw_kind not in _VALID_KINDS or (strict_enums and raw_kind == "mcp_notification"):
        if strict_enums:
            raise ValueError(f"Invalid steer kind: {raw_kind!r}.")
        raw_kind = "steer"
    kind: EventKind = raw_kind
    raw_prio = params.get("priority", "high")
    if raw_prio not in _VALID_PRIORITIES:
        if strict_enums:
            raise ValueError(f"Invalid steer priority: {raw_prio!r}.")
        raw_prio = "high"
    priority: EventPriority = raw_prio
    raw_sender = params.get("sender")
    sender = (
        raw_sender.strip()
        if isinstance(raw_sender, str) and raw_sender.strip() and "\x00" not in raw_sender
        else source
    )
    raw_data = params.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    return SteerPayload(
        source=source,
        kind=kind,
        sender=sender[:128],
        priority=priority,
        body=raw_body.strip()[:MAX_EVENT_BODY_CHARS],
        data=data,
    )


@dataclass
class EventRecord:
    """One structured steering or notification event in an agent's inbox."""

    id: str
    ts: str
    source: EventSource
    kind: EventKind
    sender: str
    body: str
    v: int = PROTOCOL_VERSION
    priority: EventPriority = "normal"
    data: dict[str, Any] = field(default_factory=dict)
    delivered: bool = False
    acked: bool = False

    def status_label(self) -> str:
        if self.acked:
            return "acked"
        if self.delivered:
            return "delivered"
        return "unread"

    def summary_line(self, limit: int = 160) -> str:
        one_line = " ".join(self.body.splitlines()).strip()
        if len(one_line) > limit:
            one_line = one_line[: limit - 3] + "..."
        return (
            f"#{self.id} [{self.kind}/{self.priority} from {self.sender}]"
            f" ({self.status_label()}): {one_line}"
        )


@dataclass
class ActiveRun:
    """Discovery metadata for a currently running Rio agent."""

    run_id: str
    pid: int
    cwd: str
    started_at: str
    inbox_path: Path


def valid_run_id(run_id: str) -> bool:
    """Return True if ``run_id`` is a safe single-segment run identifier."""
    return isinstance(run_id, str) and bool(RUN_ID_RE.fullmatch(run_id))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _clean_sender(sender: str, fallback: str) -> str:
    cleaned = "".join(ch if ch.isprintable() and ch not in "\r\n" else " " for ch in sender).strip()
    return (cleaned or fallback)[:128]


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    write_private_bytes(path, (json.dumps(payload) + "\n").encode("utf-8"), mode=0o600)


def append_event(
    inbox_path: Path,
    *,
    source: EventSource,
    kind: EventKind,
    sender: str,
    body: str,
    priority: EventPriority = "normal",
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append one Rio Event Protocol v1 line to a ``0600`` ``inbox.jsonl`` file."""
    clean_body = body.strip()
    if not clean_body:
        raise ValueError("Event body must not be empty")
    if len(clean_body) > MAX_EVENT_BODY_CHARS:
        clean_body = clean_body[:MAX_EVENT_BODY_CHARS]
    clean_sender = sender.strip() or source
    if source not in _VALID_SOURCES:
        raise ValueError(f"Invalid event source: {source!r}")
    if kind not in _VALID_KINDS:
        raise ValueError(f"Invalid event kind: {kind!r}")
    if priority not in _VALID_PRIORITIES:
        raise ValueError(f"Invalid event priority: {priority!r}")
    wire: dict[str, Any] = {
        "v": PROTOCOL_VERSION,
        "ts": datetime.now(UTC).isoformat(),
        "source": source,
        "kind": kind,
        "sender": clean_sender[:128],
        "priority": priority,
        "body": clean_body,
        "data": data if isinstance(data, dict) else {},
    }
    append_private_jsonl(inbox_path, wire)
    return wire


def list_active_runs(runs_root: Path) -> list[ActiveRun]:
    """Return currently alive Rio runs registered under ``runs_root``."""
    if not runs_root.is_dir():
        return []
    active: list[ActiveRun] = []
    for entry in sorted(runs_root.iterdir(), key=lambda p: p.name):
        meta_path = entry / "run.json"
        if not meta_path.is_file():
            continue
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        pid = raw.get("pid")
        run_id = raw.get("run_id")
        cwd = raw.get("cwd")
        started_at = raw.get("started_at")
        if (
            not isinstance(pid, int)
            or isinstance(pid, bool)
            or not isinstance(run_id, str)
            or not valid_run_id(run_id)
            or not isinstance(cwd, str)
            or not isinstance(started_at, str)
        ):
            continue
        if not _pid_alive(pid):
            continue
        active.append(
            ActiveRun(
                run_id=run_id,
                pid=pid,
                cwd=cwd,
                started_at=started_at,
                inbox_path=entry / "inbox.jsonl",
            )
        )
    active.sort(key=lambda r: r.started_at)
    return active


def resolve_run_by_cwd(runs_root: Path, cwd: Path) -> ActiveRun | None:
    """Return the most recently started active run whose working directory matches ``cwd``."""
    target = str(cwd.resolve())
    matches = [run for run in list_active_runs(runs_root) if run.cwd == target]
    return matches[-1] if matches else None


def send_steering(
    runs_root: Path,
    target_run_id: str,
    body: str,
    *,
    source: EventSource = "human",
    kind: EventKind = "steer",
    sender: str = "human",
    priority: EventPriority = "high",
    data: dict[str, Any] | None = None,
) -> Path:
    """Deliver a steering or notification event to ``target_run_id`` under ``runs_root``."""
    if not valid_run_id(target_run_id):
        raise ValueError(f"Invalid run id: {target_run_id!r}")
    target_dir = (runs_root / target_run_id).resolve()
    try:
        target_dir.relative_to(runs_root.resolve())
    except ValueError:
        raise ValueError(f"Invalid run id: {target_run_id!r}") from None
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Unknown run id: {target_run_id}")
    inbox_path = target_dir / "inbox.jsonl"
    append_event(
        inbox_path,
        source=source,
        kind=kind,
        sender=sender,
        body=body,
        priority=priority,
        data=data,
    )
    return inbox_path


def format_piggyback(events: list[EventRecord]) -> str:
    """Render undelivered inbox events to attach to a ``python`` tool result."""
    if not events:
        return ""
    header = f"[rio inbox: {len(events)} new event(s)]"
    lines = [header]
    for event in events:
        text = event.body.strip()
        if len(text) > 500:
            text = text[:497] + "..."
        sender = _clean_sender(event.sender, event.source)
        lines.append(
            f"- #{event.id} [{event.source}/{event.kind}/{event.priority} from {sender}]: {text}"
        )
    lines.append('(inspect via open("/mnt/inbox/").read(); ack via /mnt/inbox/<id>/ack)')
    return "\n".join(lines)


class EventInbox:
    """Thread-safe event and steering inbox for one ``rio mcp`` server."""

    def __init__(
        self,
        run_dir: Path,
        cwd: Path,
        *,
        run_id: str | None = None,
        runs_root: Path | None = None,
        register: bool = True,
    ) -> None:
        self.run_dir = run_dir.resolve()
        self.run_id = run_id if run_id and valid_run_id(run_id) else self.run_dir.name
        if not valid_run_id(self.run_id):
            self.run_id = "run"
        self.runs_root = (runs_root or self.run_dir.parent).resolve()
        self.cwd = cwd.resolve()
        self.inbox_path = self.run_dir / "inbox.jsonl"
        self.meta_path = self.run_dir / "run.json"
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._events: list[EventRecord] = []
        self._by_id: dict[str, EventRecord] = {}
        self._next_seq = 0
        self._offset = 0
        self._closed = False
        self._registered = False

        if register:
            ensure_private_dir(self.run_dir.parent)
            ensure_private_dir(self.run_dir)
            if not self.inbox_path.exists():
                fd = os.open(
                    self.inbox_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW, 0o600
                )
                os.close(fd)
            _write_private_json(
                self.meta_path,
                {
                    "run_id": self.run_id,
                    "pid": os.getpid(),
                    "cwd": str(self.cwd),
                    "started_at": datetime.now(UTC).isoformat(),
                },
            )
            self._registered = True

    def _append_locked(
        self,
        *,
        ts: str,
        source: EventSource,
        kind: EventKind,
        sender: str,
        priority: EventPriority,
        body: str,
        data: dict[str, Any],
    ) -> EventRecord:
        self._next_seq += 1
        event_id = f"{self._next_seq:04d}"
        record = EventRecord(
            id=event_id,
            ts=ts,
            source=source,
            kind=kind,
            sender=_clean_sender(sender, source),
            priority=priority,
            body=body,
            data=data,
        )
        self._events.append(record)
        self._by_id[event_id] = record
        while len(self._events) > MAX_INBOX_EVENTS:
            dropped = self._events.pop(0)
            self._by_id.pop(dropped.id, None)
        return record

    def _sync_file_locked(self) -> int:
        if not self.inbox_path.is_file() or self.inbox_path.is_symlink():
            return 0
        try:
            size = self.inbox_path.stat().st_size
            if size <= self._offset:
                return 0
            with self.inbox_path.open("rb") as handle:
                handle.seek(self._offset)
                raw = handle.read(MAX_INBOX_READ_BYTES)
        except OSError:
            return 0
        last_nl = raw.rfind(b"\n")
        if last_nl < 0:
            return 0
        complete = raw[: last_nl + 1]
        self._offset += len(complete)
        added = 0
        for line_bytes in complete.splitlines():
            if not line_bytes.strip():
                continue
            try:
                obj = json.loads(line_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            body = obj.get("body")
            if not isinstance(body, str) or not body.strip():
                continue
            raw_source = obj.get("source", "human")
            source: EventSource = raw_source if raw_source in _VALID_SOURCES else "system"
            raw_kind = obj.get("kind", "steer")
            kind: EventKind = raw_kind if raw_kind in _VALID_KINDS else "notify"
            raw_prio = obj.get("priority", "normal")
            priority: EventPriority = raw_prio if raw_prio in _VALID_PRIORITIES else "normal"
            sender = obj.get("sender")
            sender_str = sender if isinstance(sender, str) and sender.strip() else source
            ts = obj.get("ts")
            ts_str = ts if isinstance(ts, str) and ts else datetime.now(UTC).isoformat()
            raw_data = obj.get("data")
            data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
            self._append_locked(
                ts=ts_str,
                source=source,
                kind=kind,
                sender=sender_str[:128],
                priority=priority,
                body=body.strip()[:MAX_EVENT_BODY_CHARS],
                data=data,
            )
            added += 1
        return added

    def push(
        self,
        *,
        source: EventSource,
        kind: EventKind,
        sender: str,
        body: str,
        priority: EventPriority = "normal",
        data: dict[str, Any] | None = None,
    ) -> EventRecord:
        """Push an in-process event (e.g. MCP server notification or stdio steer)."""
        clean_body = body.strip()
        if not clean_body:
            raise ValueError("Event body must not be empty")
        with self._cond:
            self._sync_file_locked()
            record = self._append_locked(
                ts=datetime.now(UTC).isoformat(),
                source=source,
                kind=kind,
                sender=(sender.strip() or source)[:128],
                priority=priority,
                body=clean_body[:MAX_EVENT_BODY_CHARS],
                data=data if isinstance(data, dict) else {},
            )
            self._cond.notify_all()
            return replace(record, data=dict(record.data))

    def push_mcp_notification(self, server: str, method: str, params: dict[str, Any]) -> None:
        """Record a server-initiated MCP JSON-RPC notification in the inbox."""
        if method == "notifications/message":
            raw_data = params.get("data")
            level = str(params.get("level", "info"))
            body = (
                raw_data if isinstance(raw_data, str) else json.dumps(raw_data, ensure_ascii=False)
            )
            body = f"[{level}] {body}"
            priority: EventPriority = (
                "high" if level in ("warning", "error", "critical") else "normal"
            )
        elif method == "notifications/resources/updated":
            body = f"resource updated: {params.get('uri', '')}"
            priority = "normal"
        elif method == "notifications/tools/list_changed":
            body = "tools list changed"
            priority = "normal"
        elif method == "notifications/progress":
            body = f"progress {params.get('progress', '?')}/{params.get('total', '?')}"
            priority = "normal"
        elif method == "notifications/rio/steer":
            try:
                parsed = parse_steer_params(params, default_source="mcp", strict_enums=False)
            except ValueError:
                return
            self.push(
                source="mcp",
                kind="steer",
                sender=f"mcp:{server}",
                body=parsed.body,
                priority=parsed.priority,
                data={"server": server, "method": method, "params": params},
            )
            return
        else:
            body = f"{method}: {json.dumps(params, ensure_ascii=False)}" if params else method
            priority = "normal"
        self.push(
            source="mcp",
            kind="mcp_notification",
            sender=f"mcp:{server}",
            body=body,
            priority=priority,
            data={"server": server, "method": method, "params": params},
        )

    def drain_undelivered(self) -> list[EventRecord]:
        """Return and mark as delivered all events not yet surfaced to the agent."""
        with self._lock:
            self._sync_file_locked()
            fresh: list[EventRecord] = []
            for event in self._events:
                if not event.delivered:
                    event.delivered = True
                    fresh.append(replace(event, data=dict(event.data)))
            return fresh

    def list_events(self, *, unacked_only: bool = False) -> list[EventRecord]:
        with self._lock:
            self._sync_file_locked()
            if unacked_only:
                return [replace(e, data=dict(e.data)) for e in self._events if not e.acked]
            return [replace(e, data=dict(e.data)) for e in self._events]

    def get(self, event_id: str) -> EventRecord:
        with self._lock:
            self._sync_file_locked()
            found = self._by_id.get(event_id)
            if found is None:
                raise FileNotFoundError(f"Unknown inbox event: /mnt/inbox/{event_id}")
            return replace(found, data=dict(found.data))

    def ack(self, event_id: str) -> EventRecord:
        with self._lock:
            self._sync_file_locked()
            found = self._by_id.get(event_id)
            if found is None:
                raise FileNotFoundError(f"Unknown inbox event: /mnt/inbox/{event_id}")
            found.delivered = True
            found.acked = True
            return replace(found, data=dict(found.data))

    def ack_all(self) -> int:
        with self._lock:
            self._sync_file_locked()
            count = 0
            for event in self._events:
                if not event.acked:
                    event.delivered = True
                    event.acked = True
                    count += 1
            return count

    def wait(self, timeout_s: int = DEFAULT_WAIT_TIMEOUT_S) -> list[EventRecord]:
        """Block until at least one undelivered event arrives, or until ``timeout_s``."""
        if (
            not isinstance(timeout_s, int)
            or isinstance(timeout_s, bool)
            or not (1 <= timeout_s <= MAX_WAIT_TIMEOUT_S)
        ):
            raise ValueError(f"timeout_s must be an integer from 1 to {MAX_WAIT_TIMEOUT_S}")
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while not self._closed:
                self._sync_file_locked()
                fresh = [e for e in self._events if not e.delivered]
                if fresh:
                    for e in fresh:
                        e.delivered = True
                    return [replace(e, data=dict(e.data)) for e in fresh]
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self._cond.wait(timeout=min(0.05, remaining))
            return []

    def _allow_cross_workspace_peers(self) -> bool:
        section = load_user_config().get("inbox")
        return isinstance(section, dict) and section.get("cross_workspace_peers") is True

    def peers(self) -> list[ActiveRun]:
        """List active Rio runs scoped to this workspace unless cross-workspace is enabled."""
        active = list_active_runs(self.runs_root)
        if self._allow_cross_workspace_peers():
            return active
        cwd_str = str(self.cwd)
        return [run for run in active if run.cwd == cwd_str]

    def send_to_peer(
        self,
        target_run_id: str,
        body: str,
        *,
        kind: EventKind = "steer",
        priority: EventPriority = "high",
        data: dict[str, Any] | None = None,
    ) -> str:
        """Send a steering or notification event to an allowed peer Rio run."""
        if not valid_run_id(target_run_id):
            raise ValueError(f"Invalid run_id: {target_run_id!r}")
        if not self._allow_cross_workspace_peers():
            allowed = {run.run_id for run in self.peers()}
            if target_run_id not in allowed:
                raise PermissionError(f"Peer run {target_run_id!r} is outside workspace {self.cwd}")
        send_steering(
            self.runs_root,
            target_run_id,
            body,
            source="agent",
            kind=kind,
            sender=f"agent:{self.run_id}",
            priority=priority,
            data=data,
        )
        return target_run_id

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._registered:
            self.meta_path.unlink(missing_ok=True)
            self._registered = False
