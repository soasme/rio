"""Persistent session metadata, event history, and CLI inspection helpers.

Each ``rio run`` stores private (``0600``) metadata in ``<run_dir>/run.json`` and
streams raw agent NDJSON events to ``<run_dir>/events.jsonl`` in realtime so users
can inspect either a live or completed session by its full ID, unique prefix (such as
the 8-char ID shown in the status bar), ``session:<id>``, or ``last``.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rio._util import append_private_jsonl, ensure_private_dir, state_dir, write_private_bytes
from rio.extensions.types import RunUsage

SESSION_META_FILE = "run.json"
SESSION_EVENTS_FILE = "events.jsonl"
SESSION_ENTRIES_FILE = "entries.jsonl"

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def default_runs_dir() -> Path:
    """Default directory storing per-run session artifacts."""
    return state_dir() / "runs"


def validate_run_id(run_id: str) -> str:
    """Validate that ``run_id`` is a safe single-segment identifier."""
    if not isinstance(run_id, str) or not _SAFE_RUN_ID_RE.fullmatch(run_id):
        raise ValueError(f"Invalid session ID: {run_id!r}")
    return run_id


def normalize_session_ref(ref: str | None) -> str | None:
    """Strip whitespace and an optional ``session:`` prefix from a user session reference."""
    if ref is None:
        return None
    cleaned = ref.strip()
    if cleaned.startswith("session:"):
        cleaned = cleaned.removeprefix("session:").strip()
    if not cleaned or cleaned in ("last", "latest"):
        return None
    return cleaned


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class SessionRecord:
    """Summary metadata persisted in ``<run_dir>/run.json``."""

    run_id: str
    run_dir: Path
    task: str = ""
    agent: str = ""
    model: str | None = None
    thinking: str | None = None
    cwd: str = ""
    status: str = "running"
    returncode: int | None = None
    snapshot_id: str | None = None
    started_at: str = ""
    finished_at: str | None = None
    wall_duration_s: float | None = None
    api_duration_s: float | None = None
    final_text: str = ""
    stderr: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    agent_session_id: str | None = None

    @property
    def resumable_session(self) -> str | None:
        """The agent CLI's own session ID: assigned by Rio, or reported in its events."""
        reported = self.usage.get("session_id")
        return self.agent_session_id or (reported if isinstance(reported, str) else None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "run_dir": str(self.run_dir),
            "task": self.task,
            "agent": self.agent,
            "model": self.model,
            "thinking": self.thinking,
            "cwd": self.cwd,
            "status": self.status,
            "returncode": self.returncode,
            "snapshot_id": self.snapshot_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "wall_duration_s": self.wall_duration_s,
            "api_duration_s": self.api_duration_s,
            "final_text": self.final_text,
            "stderr": self.stderr,
            "usage": dict(self.usage),
            "agent_session_id": self.agent_session_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], run_dir: Path) -> SessionRecord:
        usage = data.get("usage")
        return cls(
            run_id=str(data.get("run_id") or run_dir.name),
            run_dir=run_dir,
            task=str(data.get("task") or ""),
            agent=str(data.get("agent") or ""),
            model=data.get("model") if isinstance(data.get("model"), str) else None,
            thinking=data.get("thinking") if isinstance(data.get("thinking"), str) else None,
            cwd=str(data.get("cwd") or ""),
            status=str(data.get("status") or "unknown"),
            returncode=data.get("returncode")
            if isinstance(data.get("returncode"), int)
            and not isinstance(data.get("returncode"), bool)
            else None,
            snapshot_id=data.get("snapshot_id")
            if isinstance(data.get("snapshot_id"), str)
            else None,
            started_at=str(data.get("started_at") or ""),
            finished_at=data.get("finished_at")
            if isinstance(data.get("finished_at"), str)
            else None,
            wall_duration_s=float(data["wall_duration_s"])
            if isinstance(data.get("wall_duration_s"), (int, float))
            and not isinstance(data.get("wall_duration_s"), bool)
            else None,
            api_duration_s=float(data["api_duration_s"])
            if isinstance(data.get("api_duration_s"), (int, float))
            and not isinstance(data.get("api_duration_s"), bool)
            else None,
            final_text=str(data.get("final_text") or ""),
            stderr=str(data.get("stderr") or ""),
            usage=dict(usage) if isinstance(usage, dict) else {},
            agent_session_id=data.get("agent_session_id")
            if isinstance(data.get("agent_session_id"), str)
            else None,
        )


@dataclass
class SessionHistory:
    """Full persisted record, event stream, and extension entries for one session."""

    record: SessionRecord
    events: list[dict[str, Any]] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session": self.record.to_dict(),
            "events": list(self.events),
            "entries": list(self.entries),
        }


def write_session_meta(run_dir: Path, record: SessionRecord) -> None:
    """Atomically write ``run.json`` with ``0600`` permissions."""
    ensure_private_dir(run_dir)
    target = run_dir / SESSION_META_FILE
    payload = (json.dumps(record.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".run-", suffix=".json.tmp", dir=run_dir)
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        write_private_bytes(tmp_path, payload, mode=0o600)
        os.replace(tmp_path, target)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def append_session_event(run_dir: Path, event: dict[str, Any]) -> None:
    """Append one timestamped event record to ``<run_dir>/events.jsonl`` (``0600``)."""
    append_private_jsonl(
        run_dir / SESSION_EVENTS_FILE,
        {"ts": utc_now_iso(), "event": event},
    )


def _read_session_record(run_dir: Path) -> SessionRecord:
    meta_path = run_dir / SESSION_META_FILE
    if meta_path.is_file():
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return SessionRecord.from_dict(raw, run_dir)
        except (OSError, ValueError):
            pass
    try:
        mtime = datetime.fromtimestamp(run_dir.stat().st_mtime, tz=UTC).isoformat(
            timespec="seconds"
        )
    except OSError:
        mtime = ""
    return SessionRecord(run_id=run_dir.name, run_dir=run_dir, status="unknown", started_at=mtime)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            out.append(parsed)
    return out


def _session_sort_key(rec: SessionRecord) -> tuple[str, float, str]:
    try:
        mtime = rec.run_dir.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (rec.started_at, mtime, rec.run_id)


def list_sessions(root: Path | None = None, *, limit: int = 20) -> list[SessionRecord]:
    """List recorded sessions newest-first."""
    base = root if root is not None else default_runs_dir()
    if not base.is_dir():
        return []
    records: list[SessionRecord] = []
    for child in base.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        records.append(_read_session_record(child))
    records.sort(key=_session_sort_key, reverse=True)
    return records[: max(1, limit)] if limit > 0 else records


def resolve_session(session_ref: str | None = None, *, root: Path | None = None) -> Path:
    """Resolve a session reference (exact ID, unique prefix, ``session:<id>``, or latest)."""
    base = root if root is not None else default_runs_dir()
    cleaned = normalize_session_ref(session_ref)
    if cleaned is None:
        recent = list_sessions(base, limit=1)
        if not recent:
            raise FileNotFoundError("No sessions found.")
        return recent[0].run_dir

    if not _SAFE_RUN_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid session ID: {session_ref!r}")
    if not base.is_dir():
        raise FileNotFoundError(f"Session not found: {cleaned}")

    exact = base / cleaned
    if exact.is_dir():
        return exact

    matches = sorted(
        (child for child in base.iterdir() if child.is_dir() and child.name.startswith(cleaned)),
        key=lambda p: p.name,
    )
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        shown = ", ".join(p.name[:12] for p in matches[:5])
        raise ValueError(f"Ambiguous session ID prefix {cleaned!r}; matches: {shown}")
    raise FileNotFoundError(f"Session not found: {cleaned}")


def load_session_history(run_dir: Path) -> SessionHistory:
    """Load full metadata, events, and extension entries for ``run_dir``."""
    record = _read_session_record(run_dir)
    raw_events = _read_jsonl(run_dir / SESSION_EVENTS_FILE)
    entries = _read_jsonl(run_dir / SESSION_ENTRIES_FILE)
    # Reconstruct usage from events if run.json is missing or still running.
    if raw_events and not record.usage:
        usage = RunUsage()
        for item in raw_events:
            ev = item.get("event") if isinstance(item.get("event"), dict) else item
            if isinstance(ev, dict):
                usage.ingest_event(ev)
        record.usage = usage.to_dict()
        if record.api_duration_s is None and usage.api_duration_s is not None:
            record.api_duration_s = usage.api_duration_s
    return SessionHistory(record=record, events=raw_events, entries=entries)


def _usage_from_dict(data: dict[str, Any]) -> RunUsage:
    return RunUsage(
        input_tokens=data.get("input_tokens")
        if isinstance(data.get("input_tokens"), int)
        else None,
        output_tokens=data.get("output_tokens")
        if isinstance(data.get("output_tokens"), int)
        else None,
        cache_read_tokens=data.get("cache_read_tokens")
        if isinstance(data.get("cache_read_tokens"), int)
        else None,
        cache_write_tokens=data.get("cache_write_tokens")
        if isinstance(data.get("cache_write_tokens"), int)
        else None,
        total_tokens=data.get("total_tokens")
        if isinstance(data.get("total_tokens"), int)
        else None,
        cost_usd=float(data["cost_usd"])
        if isinstance(data.get("cost_usd"), (int, float))
        else None,
        session_id=data.get("session_id") if isinstance(data.get("session_id"), str) else None,
        model=data.get("model") if isinstance(data.get("model"), str) else None,
        api_duration_ms=data.get("api_duration_ms")
        if isinstance(data.get("api_duration_ms"), int)
        else None,
        duration_ms=data.get("duration_ms") if isinstance(data.get("duration_ms"), int) else None,
    )


def _fmt_secs(seconds: float) -> str:
    clamped = max(0.0, seconds)
    if clamped < 60.0:
        return f"{clamped:.1f}s"
    minutes = int(clamped) // 60
    rem = clamped - minutes * 60
    return f"{minutes}m{rem:.1f}s"


def _fmt_duration(wall_s: float | None, api_s: float | None) -> str:
    if wall_s is None and api_s is None:
        return "-"
    if api_s is not None and wall_s is not None:
        return f"api {_fmt_secs(api_s)} / wall {_fmt_secs(wall_s)}"
    if wall_s is not None:
        return f"wall {_fmt_secs(wall_s)}"
    assert api_s is not None
    return f"api {_fmt_secs(api_s)}"


def _fmt_tokens_cost(usage: RunUsage, model: str | None) -> tuple[str, str]:
    total = usage.effective_total_tokens
    tok_s = "-" if total is None else ("1 token" if total == 1 else f"{total:,} tokens")
    cost, estimated = usage.resolved_cost(model)
    cost_s = "-" if cost is None else (f"~${cost:.4f}" if estimated else f"${cost:.4f}")
    return tok_s, cost_s


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(f"{prefix}{line}" for line in text.rstrip("\n").splitlines())


def _format_tool_payload(payload: Any) -> str:
    if payload is None:
        return ""
    if isinstance(payload, dict):
        if isinstance(payload.get("code"), str):
            return payload["code"]
        return json.dumps(payload, ensure_ascii=False, indent=2)
    return str(payload)


def _format_tool_output(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            else:
                parts.append(str(item))
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False, indent=2)


def _render_event_transcript(raw_events: Sequence[dict[str, Any]]) -> list[str]:
    """Convert raw NDJSON agent events into readable chronological transcript blocks."""
    blocks: list[str] = []
    stream_think: list[str] = []
    stream_text: list[str] = []

    def _flush_streams() -> None:
        if stream_think:
            blocks.append("[thinking]\n" + _indent("".join(stream_think)))
            stream_think.clear()
        if stream_text:
            blocks.append("[assistant]\n" + _indent("".join(stream_text)))
            stream_text.clear()

    for item in raw_events:
        ev = item.get("event") if isinstance(item.get("event"), dict) else item
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if not isinstance(kind, str):
            agy_event = ev.get("event")
            if agy_event == "step_update":
                step = ev.get("step_update")
                if not isinstance(step, dict):
                    continue
                step_type = step.get("step_type")
                step_state = step.get("state")
                if step_type == "agent_response":
                    delta = step.get("text_delta")
                    if isinstance(delta, str) and delta:
                        stream_text.append(delta)
                    continue
                _flush_streams()
                if step_type == "tool":
                    tool_info = step.get("tool_info")
                    info = tool_info if isinstance(tool_info, dict) else {}
                    name = str(step.get("tool_name") or info.get("name") or "tool")
                    if step_state == "ACTIVE":
                        body = _format_tool_payload(info.get("parameters"))
                        entry = f"[tool] {name}"
                        if body.strip():
                            entry += "\n" + _indent(body)
                        blocks.append(entry)
                    elif step_state == "DONE" and info.get("output"):
                        out = _format_tool_output(info.get("output"))
                        blocks.append("[tool_result]\n" + _indent(out))
            elif agy_event == "result":
                _flush_streams()
                res = ev.get("result")
                if isinstance(res, dict):
                    for key in ("response", "result", "text"):
                        val = res.get(key)
                        if isinstance(val, str) and val.strip():
                            blocks.append("[result]\n" + _indent(val))
                            break
            continue

        if kind == "stream_event":
            inner = ev.get("event")
            if isinstance(inner, dict) and inner.get("type") == "content_block_delta":
                delta = inner.get("delta")
                if isinstance(delta, dict):
                    dtype = delta.get("type")
                    if dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                        stream_think.append(delta["thinking"])
                    elif dtype == "text_delta" and isinstance(delta.get("text"), str):
                        stream_text.append(delta["text"])
            continue

        if (
            kind == "message"
            and ev.get("role") == "assistant"
            and isinstance(ev.get("content"), str)
        ):
            if ev.get("delta"):
                stream_text.append(ev["content"])
                continue
            _flush_streams()
            if ev["content"].strip():
                blocks.append("[assistant]\n" + _indent(ev["content"]))
            continue

        _flush_streams()

        if kind in ("system", "init"):
            model = ev.get("model")
            if isinstance(model, str) and model:
                blocks.append(f"[init] model={model}")
            continue

        if kind == "assistant":
            message = ev.get("message")
            content = message.get("content") if isinstance(message, dict) else ev.get("content")
            if isinstance(content, str) and content.strip():
                blocks.append("[assistant]\n" + _indent(content))
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "thinking" and isinstance(block.get("thinking"), str):
                        blocks.append("[thinking]\n" + _indent(block["thinking"]))
                    elif btype == "tool_use" and isinstance(block.get("name"), str):
                        body = _format_tool_payload(block.get("input"))
                        entry = f"[tool] {block['name']}"
                        if body.strip():
                            entry += "\n" + _indent(body)
                        blocks.append(entry)
                    elif (
                        btype == "text"
                        and isinstance(block.get("text"), str)
                        and block["text"].strip()
                    ):
                        blocks.append("[assistant]\n" + _indent(block["text"]))
            continue

        if kind == "user":
            message = ev.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        out = _format_tool_output(block.get("content"))
                        blocks.append("[tool_result]\n" + _indent(out or "(empty)"))
            continue

        if kind == "tool_use":
            name = str(ev.get("tool_name") or ev.get("name") or "tool")
            body = _format_tool_payload(ev.get("parameters") or ev.get("input"))
            entry = f"[tool] {name}"
            if body.strip():
                entry += "\n" + _indent(body)
            blocks.append(entry)
            continue

        if kind == "tool_result":
            out = _format_tool_output(ev.get("output") or ev.get("content"))
            blocks.append("[tool_result]\n" + _indent(out or "(empty)"))
            continue

        if kind in ("item.started", "item.completed"):
            it = ev.get("item")
            if not isinstance(it, dict):
                continue
            itype = it.get("type")
            if itype == "reasoning" and isinstance(it.get("text"), str) and it["text"].strip():
                blocks.append("[thinking]\n" + _indent(it["text"]))
            elif itype in ("mcp_tool_call", "command_execution", "tool_call"):
                name = str(it.get("tool") or it.get("name") or it.get("command") or itype)
                if kind == "item.started":
                    body = _format_tool_payload(it.get("arguments") or it.get("input"))
                    entry = f"[tool] {name}"
                    if body.strip():
                        entry += "\n" + _indent(body)
                    blocks.append(entry)
                elif (
                    isinstance(it.get("aggregated_output"), str) and it["aggregated_output"].strip()
                ):
                    blocks.append("[tool_result]\n" + _indent(it["aggregated_output"]))
            elif (
                itype == "agent_message" and isinstance(it.get("text"), str) and it["text"].strip()
            ):
                blocks.append("[assistant]\n" + _indent(it["text"]))
            continue

        if kind == "result":
            for key in ("result", "response", "text"):
                val = ev.get(key)
                if isinstance(val, str) and val.strip():
                    blocks.append("[result]\n" + _indent(val))
                    break
            continue

        if kind == "rio.stdout":
            text = ev.get("text")
            if isinstance(text, str) and text.strip():
                blocks.append("[stdout]\n" + _indent(text))

    _flush_streams()
    return blocks


def format_session_history(history: SessionHistory) -> str:
    """Format a complete human-readable inspection report for one session."""
    rec = history.record
    usage = _usage_from_dict(rec.usage)
    tok_s, cost_s = _fmt_tokens_cost(usage, rec.model)
    dur_s = _fmt_duration(rec.wall_duration_s, rec.api_duration_s)
    exit_part = f", exit {rec.returncode}" if rec.returncode is not None else ""
    model_s = rec.model or usage.model or "-"
    lines = [
        f"Session: {rec.run_id} ({rec.status}{exit_part})",
        f"Agent:   {rec.agent or '-'}  Model: {model_s}  Cwd: {rec.cwd or '-'}",
        f"Started: {rec.started_at or '-'}  Duration: {dur_s}",
        f"Usage:   {tok_s}  Cost: {cost_s}",
        f"Dir:     {rec.run_dir}",
    ]
    if rec.snapshot_id:
        lines.append(f"Snapshot: {rec.snapshot_id}")
    if rec.task:
        lines.append("")
        lines.append("Task:")
        lines.append(_indent(rec.task))

    transcript = _render_event_transcript(history.events)
    if transcript:
        lines.append("")
        lines.append(f"History ({len(history.events)} events):")
        for block in transcript:
            lines.append("")
            lines.append(block)
    elif rec.final_text:
        lines.append("")
        lines.append("Final Output:")
        lines.append(_indent(rec.final_text))

    if history.entries:
        lines.append("")
        lines.append(f"Entries ({len(history.entries)}):")
        for entry in history.entries:
            lines.append(_indent(json.dumps(entry, ensure_ascii=False)))

    if rec.stderr.strip():
        lines.append("")
        lines.append("Stderr:")
        lines.append(_indent(rec.stderr))

    return "\n".join(lines)


def format_session_list(records: Sequence[SessionRecord]) -> str:
    """Format a compact list of recent sessions."""
    if not records:
        return "No sessions recorded."
    lines: list[str] = []
    for rec in records:
        usage = _usage_from_dict(rec.usage)
        tok_s, cost_s = _fmt_tokens_cost(usage, rec.model)
        dur_s = _fmt_duration(rec.wall_duration_s, rec.api_duration_s)
        task_preview = " ".join(rec.task.split())
        if len(task_preview) > 50:
            task_preview = task_preview[:47] + "..."
        lines.append(
            f"{rec.run_id[:8]}  {rec.status:<11}  {rec.agent or '-':<7}  "
            f"{tok_s:<12}  {cost_s:<8}  {dur_s:<20}  {task_preview}"
        )
    return "\n".join(lines)
