"""A session as a chat: user turns from the page's log, the rest from the agent's events.

Agent CLIs do not echo the user's message, so the page logs each message it
sends in ``<run_dir>/web.jsonl`` with the event count at that moment; the chat
puts it before the events that answer it. A run that fails to start logs an
``error`` the same way. A session started elsewhere shows its
recorded task as the first message.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rio.sessions import SESSION_EVENTS_FILE, load_session_history

TURNS_FILE = "web.jsonl"
TOOL_CHARS = 8000


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in value
        )
    return "" if value is None else json.dumps(value, ensure_ascii=False)


def _input(value: Any) -> str:
    if isinstance(value, dict) and set(value) == {"code"} and isinstance(value["code"], str):
        return value["code"]  # Rio's python tool: show the code itself
    return _text(value)


def _clip(text: str) -> str:
    return text if len(text) <= TOOL_CHARS else text[:TOOL_CHARS] + "\n… (clipped)"


def items(event: dict[str, Any]) -> list[dict[str, Any]]:
    """The chat items one agent event adds: ``assistant``, ``thinking``, ``tool``, ``result``."""
    kind = event.get("type")
    if kind is None and event.get("event") == "step_update":  # agy
        step = event.get("step_update")
        if not isinstance(step, dict):
            return []
        step_type = step.get("step_type")
        step_state = step.get("state")
        if step_type == "agent_response":
            delta = step.get("text_delta")
            return (
                [{"role": "assistant", "text": delta, "delta": True}]
                if isinstance(delta, str) and delta
                else []
            )
        if step_type == "tool":
            tool_info = step.get("tool_info")
            info = tool_info if isinstance(tool_info, dict) else {}
            step_id = str(step.get("step_index", ""))
            if step_state == "ACTIVE":
                name = str(step.get("tool_name") or info.get("name") or "tool")
                return [
                    {
                        "role": "tool",
                        "id": step_id,
                        "name": name,
                        "input": _clip(_input(info.get("parameters"))),
                    }
                ]
            if step_state == "DONE":
                return [
                    {
                        "role": "result",
                        "id": step_id,
                        "output": _clip(_text(info.get("output"))),
                    }
                ]
        return []
    if kind == "assistant":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        out: list[dict[str, Any]] = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and str(block.get("text", "")).strip():
                out.append({"role": "assistant", "text": block["text"]})
            elif btype == "thinking" and str(block.get("thinking", "")).strip():
                out.append({"role": "thinking", "text": block["thinking"]})
            elif btype == "tool_use":
                out.append(
                    {
                        "role": "tool",
                        "id": str(block.get("id", "")),
                        "name": str(block.get("name", "tool")),
                        "input": _clip(_input(block.get("input"))),
                    }
                )
        return out
    if kind == "user":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        return [
            {
                "role": "result",
                "id": str(block.get("tool_use_id", "")),
                "output": _clip(_text(block.get("content"))),
            }
            for block in (content if isinstance(content, list) else [])
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
    if kind == "message" and event.get("role") == "assistant":  # gemini
        text = _text(event.get("content"))
        return (
            [{"role": "assistant", "text": text, "delta": bool(event.get("delta"))}] if text else []
        )
    if kind == "tool_use":  # gemini
        return [
            {
                "role": "tool",
                "id": str(event.get("tool_id", "")),
                "name": str(event.get("tool_name", "tool")),
                "input": _clip(_input(event.get("parameters"))),
            }
        ]
    if kind == "tool_result":  # gemini
        return [
            {
                "role": "result",
                "id": str(event.get("tool_id", "")),
                "output": _clip(_text(event.get("output"))),
            }
        ]
    if kind in ("item.started", "item.completed"):  # codex
        item = event.get("item")
        if not isinstance(item, dict):
            return []
        itype = item.get("type")
        if itype == "agent_message" and kind == "item.completed":
            return [{"role": "assistant", "text": _text(item.get("text"))}]
        if itype == "reasoning" and kind == "item.completed":
            return [{"role": "thinking", "text": _text(item.get("text"))}]
        if itype in ("mcp_tool_call", "command_execution"):
            if kind == "item.started":
                return [
                    {
                        "role": "tool",
                        "id": str(item.get("id", "")),
                        "name": str(item.get("tool") or item.get("command") or itype),
                        "input": _clip(_input(item.get("arguments"))),
                    }
                ]
            result = item.get("result")
            output = item.get("aggregated_output") or (
                result.get("content") if isinstance(result, dict) else result
            )
            return [
                {"role": "result", "id": str(item.get("id", "")), "output": _clip(_text(output))}
            ]
    return []


def log_turn(run_dir: Path, role: str, text: str) -> None:
    """Record a message this page sends (``user``) or a failure to run it (``error``)."""
    events = run_dir / SESSION_EVENTS_FILE
    try:
        at = sum(1 for _ in events.open("rb"))
    except OSError:
        at = 0
    run_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(run_dir / TURNS_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        ts = datetime.now(UTC).isoformat(timespec="seconds")
        line = {"at": at, "role": role, "text": text, "ts": ts}
        f.write(json.dumps(line, ensure_ascii=False) + "\n")


def _turns(run_dir: Path) -> list[tuple[int, str, str, str | None]]:
    out = []
    try:
        lines = (run_dir / TURNS_FILE).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            turn = json.loads(line)
            ts = turn.get("ts")
            out.append(
                (
                    int(turn["at"]),
                    str(turn.get("role", "user")),
                    str(turn["text"]),
                    ts if isinstance(ts, str) else None,
                )
            )
        except (ValueError, KeyError, TypeError):
            continue
    return out


def title(run_dir: Path, task: str) -> str:
    """The first message: ``run.json`` keeps only the latest task once a run is resumed."""
    first = next((text for _, role, text, _ts in _turns(run_dir) if role == "user"), task)
    return " ".join(first.split())[:120]


def conversation(
    run_dir: Path, events_seen: int = 0, turns_seen: int = 0
) -> tuple[list[dict[str, Any]], int, int]:
    """Chat items after the given counts of events and turns, and the new counts.

    An item carries ``ts``, when it was recorded, if known: the page shows how long a turn worked.
    """
    history = load_session_history(run_dir)
    turns = _turns(run_dir)
    if not turns and history.record.task:
        turns = [(0, "user", history.record.task, None)]
    events = history.events
    out: list[dict[str, Any]] = []
    t = turns_seen
    for i in range(events_seen, len(events) + 1):
        while t < len(turns) and turns[t][0] <= i:
            _, role, text, ts = turns[t]
            out.append({"role": role, "text": text} | ({"ts": ts} if ts else {}))
            t += 1
        if i < len(events):
            raw = events[i]
            inner = raw.get("event")
            ts = raw.get("ts")
            for item in items(inner if isinstance(inner, dict) else raw):
                out.append(item | {"ts": ts} if isinstance(ts, str) and ts else item)
    return out, len(events), t
