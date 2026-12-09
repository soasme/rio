"""Steering and event inbox protocol (v1) for Rio agents.

Unifies three asynchronous event sources into one ordered inbox per running
``rio mcp`` server:

1. **MCP server notifications** pushed live from connected stdio / Streamable
   HTTP MCP servers (``source="mcp"``, ``kind="mcp_notification"``).
2. **Human steering** sent via ``rio steer`` or ACP ``_rio/steer``
   (``source="human"``, ``kind="steer"``).
3. **Peer agent steering** sent from another agent via ``/mnt/inbox`` or
   ``rio steer --source agent`` (``source="agent"``, ``kind="steer"``).

Every event is one JSON message file in a Maildir at ``<run_dir>/inbox/``
(``tmp/``, ``new/``, ``cur/``; dirs ``0700``, files ``0600``). Writers create
``tmp/<name>`` and rename it into ``new/``. Delivery moves ``new/<name>`` to
``cur/<name>:2,``; acknowledgement adds the ``S`` flag. All state lives on disk,
so a new ``EventInbox`` on the same run dir resumes where the last one stopped.
Active runs register ``run.json`` while alive and remove it on close.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args

from rio._util import _O_NOFOLLOW, ensure_private_dir, load_user_config, write_private_bytes

PROTOCOL_VERSION = 1
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_EVENT_BODY_CHARS = 16_384
# A full body fits even when every char is JSON-escaped (6 bytes); the rest is for ``data``.
MAX_EVENT_BYTES = 8 * MAX_EVENT_BODY_CHARS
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


def valid_run_id(run_id: str) -> bool:
    """Return True if ``run_id`` is a safe single-segment run identifier."""
    return isinstance(run_id, str) and bool(RUN_ID_RE.fullmatch(run_id))


RUN_LOCK = "run.lock"


def _hold_run_lock(run_dir: Path) -> int:
    """Take the run's exclusive ``flock``; the kernel drops it when the process dies."""
    fd = os.open(run_dir / RUN_LOCK, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise OSError(f"Run is already active: {run_dir.name}") from None
    return fd


def run_is_active(run_dir: Path) -> bool:
    """Whether a live process holds ``run_dir``'s lock (immune to PID reuse)."""
    try:
        fd = os.open(run_dir / RUN_LOCK, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(fd)
    return False


def _clean_sender(sender: str, fallback: str) -> str:
    cleaned = "".join(ch if ch.isprintable() and ch not in "\r\n" else " " for ch in sender).strip()
    return (cleaned or fallback)[:128]


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    write_private_bytes(path, (json.dumps(payload) + "\n").encode("utf-8"), mode=0o600)


_HOST = re.sub(r"[^A-Za-z0-9-]", "_", socket.gethostname())[:64] or "localhost"
_name_lock = threading.Lock()
_last_ns = 0


def _unique_name() -> str:
    """Return a Maildir ``time.unique.host`` name; time is strictly increasing per process."""
    global _last_ns
    with _name_lock:
        _last_ns = max(time.time_ns(), _last_ns + 1)
        now = _last_ns
    return f"{now}.{secrets.token_hex(6)}.{_HOST}"


def _event_id(name: str) -> str:
    """Return the short event id (the unique part) of a Maildir file name."""
    base = name.split(":", 1)[0]
    parts = base.split(".")
    return parts[1] if len(parts) >= 3 else base


def _maildir(run_dir: Path) -> Path:
    root = run_dir / "inbox"
    for sub in (root, root / "tmp", root / "new", root / "cur"):
        if sub.is_symlink():
            raise OSError(f"Refusing to follow symlink: {sub}")
        ensure_private_dir(sub)
    return root


def _parse_message(raw: bytes, name: str, *, delivered: bool, acked: bool) -> EventRecord | None:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(obj, dict):
        return None
    body = obj.get("body")
    if not isinstance(body, str) or not body.strip():
        return None
    raw_source = obj.get("source", "human")
    source: EventSource = raw_source if raw_source in _VALID_SOURCES else "system"
    raw_kind = obj.get("kind", "steer")
    kind: EventKind = raw_kind if raw_kind in _VALID_KINDS else "notify"
    raw_prio = obj.get("priority", "normal")
    priority: EventPriority = raw_prio if raw_prio in _VALID_PRIORITIES else "normal"
    sender = obj.get("sender")
    ts = obj.get("ts")
    raw_data = obj.get("data")
    return EventRecord(
        id=_event_id(name),
        ts=ts if isinstance(ts, str) else "",
        source=source,
        kind=kind,
        sender=_clean_sender(sender if isinstance(sender, str) else "", source),
        priority=priority,
        body=body.strip()[:MAX_EVENT_BODY_CHARS],
        data=raw_data if isinstance(raw_data, dict) else {},
        delivered=delivered,
        acked=acked,
    )


def _read_message(path: Path, *, delivered: bool, acked: bool) -> EventRecord | None:
    """Read one message file without following symlinks; ``None`` if missing or invalid."""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read(MAX_EVENT_BYTES + 1)
    if len(raw) > MAX_EVENT_BYTES:
        return None
    return _parse_message(raw, path.name, delivered=delivered, acked=acked)


def deliver_event(
    run_dir: Path,
    *,
    source: EventSource,
    kind: EventKind,
    sender: str,
    body: str,
    priority: EventPriority = "normal",
    data: dict[str, Any] | None = None,
) -> EventRecord:
    """Deliver one Rio Event Protocol v1 message into ``run_dir``'s Maildir ``new/``."""
    clean_body = body.strip()
    if not clean_body:
        raise ValueError("Event body must not be empty")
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
        "sender": (sender.strip() or source)[:128],
        "priority": priority,
        "body": clean_body[:MAX_EVENT_BODY_CHARS],
        "data": data if isinstance(data, dict) else {},
    }
    raw = json.dumps(wire, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_EVENT_BYTES:
        raise ValueError(f"Event exceeds {MAX_EVENT_BYTES} bytes")
    root = _maildir(run_dir)
    name = _unique_name()
    tmp = root / "tmp" / name
    try:
        write_private_bytes(tmp, raw)
        os.rename(tmp, root / "new" / name)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    record = _parse_message(raw, name, delivered=False, acked=False)
    assert record is not None
    return record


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
        if not run_is_active(entry):
            continue
        active.append(
            ActiveRun(
                run_id=run_id,
                pid=pid,
                cwd=cwd,
                started_at=started_at,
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
) -> bool:
    """Deliver an event to ``target_run_id``'s Maildir; return whether that run is live now.

    A message to an idle run (e.g. an ACP session between turns) waits in ``new/``.
    """
    if not valid_run_id(target_run_id):
        raise ValueError(f"Invalid run id: {target_run_id!r}")
    target_dir = (runs_root / target_run_id).resolve()
    try:
        target_dir.relative_to(runs_root.resolve())
    except ValueError:
        raise ValueError(f"Invalid run id: {target_run_id!r}") from None
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Unknown run id: {target_run_id}")
    deliver_event(
        target_dir,
        source=source,
        kind=kind,
        sender=sender,
        body=body,
        priority=priority,
        data=data,
    )
    return run_is_active(target_dir)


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
    """Event and steering inbox of one run dir, backed by a Maildir under ``<run_dir>/inbox``."""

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
        self.maildir = self.run_dir / "inbox"
        self.meta_path = self.run_dir / "run.json"
        self._cond = threading.Condition()
        self._closed = False
        self._registered = False
        self._lock_fd: int | None = None

        if register:
            ensure_private_dir(self.run_dir.parent)
            ensure_private_dir(self.run_dir)
            _maildir(self.run_dir)
            self._lock_fd = _hold_run_lock(self.run_dir)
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

    def _names(self, sub: str) -> list[str]:
        try:
            return sorted(n for n in os.listdir(self.maildir / sub) if not n.startswith("."))
        except OSError:
            return []

    def _entries(self) -> list[tuple[str, str]]:
        """Return ``(subdir, name)`` for every message, oldest first."""
        entries = [("new", n) for n in self._names("new")] + [
            ("cur", n) for n in self._names("cur")
        ]
        entries.sort(key=lambda e: e[1].split(":", 1)[0])
        return entries[-MAX_INBOX_EVENTS:]

    def _load(self, sub: str, name: str) -> EventRecord | None:
        flags = name.split(":2,", 1)[1] if sub == "cur" and ":2," in name else ""
        return _read_message(self.maildir / sub / name, delivered=sub == "cur", acked="S" in flags)

    def _find(self, event_id: str) -> tuple[str, str]:
        for sub, name in self._entries():
            if _event_id(name) == event_id:
                return sub, name
        raise FileNotFoundError(f"Unknown inbox event: /mnt/inbox/{event_id}")

    def _mark_seen(self, sub: str, name: str) -> bool:
        """Set the ``S`` flag; return False if already set or the file moved meanwhile."""
        base, _, info = name.partition(":2,")
        if "S" in info:
            return False
        flags = "".join(sorted({*info, "S"}))
        try:
            os.rename(self.maildir / sub / name, self.maildir / "cur" / f"{base}:2,{flags}")
        except FileNotFoundError:
            return False
        return True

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
        """Deliver an in-process event (e.g. MCP server notification or stdio steer)."""
        record = deliver_event(
            self.run_dir,
            source=source,
            kind=kind,
            sender=sender,
            body=body,
            priority=priority,
            data=data,
        )
        with self._cond:
            self._cond.notify_all()
        return record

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
        try:
            self.push(
                source="mcp",
                kind="mcp_notification",
                sender=f"mcp:{server}",
                body=body,
                priority=priority,
                data={"server": server, "method": method, "params": params},
            )
        except ValueError:
            # Oversized params: keep the (capped) body, drop the raw params.
            self.push(
                source="mcp",
                kind="mcp_notification",
                sender=f"mcp:{server}",
                body=body,
                priority=priority,
                data={"server": server, "method": method},
            )

    def drain_undelivered(self) -> list[EventRecord]:
        """Move every message in ``new/`` to ``cur/`` and return those this call moved."""
        fresh: list[EventRecord] = []
        for name in self._names("new"):
            record = self._load("new", name)
            if record is None:
                continue
            try:
                os.rename(self.maildir / "new" / name, self.maildir / "cur" / f"{name}:2,")
            except FileNotFoundError:
                continue
            record.delivered = True
            fresh.append(record)
        return fresh

    def list_events(self, *, unacked_only: bool = False) -> list[EventRecord]:
        records = [r for sub, name in self._entries() if (r := self._load(sub, name))]
        if unacked_only:
            return [r for r in records if not r.acked]
        return records

    def get(self, event_id: str) -> EventRecord:
        record = self._load(*self._find(event_id))
        if record is None:
            raise FileNotFoundError(f"Unknown inbox event: /mnt/inbox/{event_id}")
        return record

    def ack(self, event_id: str) -> EventRecord:
        # Retry once if a concurrent drain moved the file between find and rename.
        for _ in range(2):
            sub, name = self._find(event_id)
            if "S" in name.partition(":2,")[2] or self._mark_seen(sub, name):
                return self.get(event_id)
        raise FileNotFoundError(f"Unknown inbox event: /mnt/inbox/{event_id}")

    def ack_all(self) -> int:
        return sum(self._mark_seen(sub, name) for sub, name in self._entries())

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
                fresh = self.drain_undelivered()
                if fresh:
                    return fresh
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
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None
