"""Ephemeral in-place thinking/progress block for ``rio run`` in human TTY mode.

Renders live progress (thinking traces, tool calls, tool output summaries) on stderr
and erases the entire block on each update and on completion so that only the final
assistant text remains on stdout. Disabled automatically in ``--format=json`` mode or
when stderr is not a terminal (override with ``RIO_PROGRESS=1|0``).
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from rio._util import load_user_config
from rio.agents import OutputFormat
from rio.extensions.types import RunUiFinish, RunUiStart, RunUsage

MAX_BODY_LINES = 5
DEFAULT_COLUMNS = 80
TICK_INTERVAL_S = 0.5
DEFAULT_FINAL_OUTPUT = "{session} | {tokens} | {cost} | {duration}"

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b.")
_TEMPLATE_KEY_RE = re.compile(r"\{([a-z_]+)\}")
_HIDE_CURSOR = "\x1b[?25l"
_SHOW_CURSOR = "\x1b[?25h"
_DIM = "\x1b[2m"
_RESET = "\x1b[0m"
_CLEAR_LINE = "\r\x1b[2K"
_UP_AND_CLEAR = "\x1b[1A\r\x1b[2K"


def enabled(stream: TextIO, *, output_format: OutputFormat = "compact") -> bool:
    """Return whether ephemeral progress should render (compact human mode only)."""
    if output_format != "compact":
        return False
    override = os.environ.get("RIO_PROGRESS")
    if override in ("0", "1"):
        return override == "1"
    return stream.isatty() and os.environ.get("TERM") != "dumb"


def _char_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def sanitize_line(text: str) -> str:
    """Strip ANSI escapes and control characters so model text cannot break cursor math."""
    cleaned = _ANSI_RE.sub("", text).replace("\t", "  ")
    return "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)


def clip_width(text: str, max_columns: int) -> str:
    """Truncate ``text`` to at most ``max_columns`` display cells so it never auto-wraps."""
    if max_columns <= 0:
        return ""
    out: list[str] = []
    width = 0
    for ch in text:
        w = _char_width(ch)
        if width + w > max_columns:
            if max_columns >= 3 and out:
                while out and width + 3 > max_columns:
                    width -= _char_width(out.pop())
                out.append("...")
            break
        out.append(ch)
        width += w
    return "".join(out)


def _format_tool_label(name: str) -> str:
    clean = name.removeprefix("mcp__rio__")
    return clean or "tool"


def _summarize_tool_input(name: str, raw_input: Any) -> str:
    if not isinstance(raw_input, dict):
        return ""
    code = raw_input.get("code")
    if isinstance(code, str):
        lines = [line.strip() for line in code.splitlines() if line.strip()]
        non_comments = [line for line in lines if not line.startswith("#")]
        return "\n".join((non_comments or lines)[:MAX_BODY_LINES])
    cmd = raw_input.get("command")
    if isinstance(cmd, str):
        return cmd.strip()
    parts = [f"{k}={v!r}" for k, v in list(raw_input.items())[:3]]
    return ", ".join(parts)


def _summarize_tool_result(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        texts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                texts.append(item["text"])
            elif isinstance(item, str):
                texts.append(item)
        return "\n".join(texts).strip()
    return ""


def extract_usage(target: RunUsage, event: dict[str, Any]) -> None:
    """Extract session ID, token counts, and USD cost from one NDJSON agent event."""
    target.ingest_event(event)


def osc8_link(uri: str, label: str) -> str:
    """Wrap ``label`` in an OSC 8 terminal hyperlink pointing to ``uri``."""
    return f"\x1b]8;;{uri}\x1b\\{label}\x1b]8;;\x1b\\"


def format_tokens(usage: RunUsage) -> str:
    """Format total tokens for the final output footer."""
    total = usage.effective_total_tokens
    if total is None:
        return "-"
    return "1 token" if total == 1 else f"{total:,} tokens"


def format_cost(usage: RunUsage, *, model: str | None = None) -> str:
    """Format exact or estimated USD cost up to four decimal places (``$0.xxxx``)."""
    cost, estimated = usage.resolved_cost(model)
    if cost is None:
        return "-"
    prefix = "~$" if estimated else "$"
    return f"{prefix}{cost:.4f}"


def format_seconds(seconds: float) -> str:
    """Format a duration in seconds compactly (``4.2s`` or ``1m12.3s``)."""
    clamped = max(0.0, seconds)
    if clamped < 60.0:
        return f"{clamped:.1f}s"
    minutes = int(clamped) // 60
    rem = clamped - minutes * 60
    return f"{minutes}m{rem:.1f}s"


def format_duration(wall_s: float, api_s: float | None = None) -> str:
    """Format API and wall duration (``api 3.1s / wall 4.2s`` or ``wall 4.2s``)."""
    if api_s is not None:
        return f"api {format_seconds(api_s)} / wall {format_seconds(wall_s)}"
    return f"wall {format_seconds(wall_s)}"


def load_final_output_template(home: Path | None = None) -> str:
    """Resolve the final output footer template (``RIO_FINAL_OUTPUT`` > config > default)."""
    env_override = os.environ.get("RIO_FINAL_OUTPUT")
    if env_override is not None:
        return env_override
    raw = load_user_config(home).get("final_output")
    if isinstance(raw, str):
        return raw
    return DEFAULT_FINAL_OUTPUT


def render_final_footer(
    template: str,
    *,
    run_id: str,
    run_dir: Path,
    agent: str,
    model: str | None,
    returncode: int,
    duration_s: float,
    usage: RunUsage,
    api_duration_s: float | None = None,
    snapshot_id: str | None = None,
    hyperlink: bool = True,
) -> str:
    """Render a user-customizable final output footer in a single safe pass."""
    if not template:
        return ""
    resolved = run_dir.resolve()
    short_id = run_id[:8] if run_id else resolved.name[:8]
    session_field = (
        osc8_link(resolved.as_uri(), f"session:{short_id}") if hyperlink else str(resolved)
    )
    total_tok = usage.effective_total_tokens
    effective_api_s = api_duration_s if api_duration_s is not None else usage.api_duration_s
    values: dict[str, str] = {
        "session": session_field,
        "run_id": run_id,
        "run_dir": str(resolved),
        "session_id": usage.session_id or run_id,
        "tokens": format_tokens(usage),
        "input_tokens": "-" if usage.input_tokens is None else str(usage.input_tokens),
        "output_tokens": "-" if usage.output_tokens is None else str(usage.output_tokens),
        "total_tokens": "-" if total_tok is None else str(total_tok),
        "cost": format_cost(usage, model=model),
        "agent": agent,
        "model": model or usage.model or "-",
        "duration": format_duration(duration_s, effective_api_s),
        "api_duration": "-" if effective_api_s is None else format_seconds(effective_api_s),
        "wall_duration": format_seconds(duration_s),
        "returncode": str(returncode),
        "snapshot_id": snapshot_id or "-",
    }
    return _TEMPLATE_KEY_RE.sub(lambda m: values.get(m.group(1), m.group(0)), template)


@dataclass
class ProgressState:
    """Normalized progress snapshot and final-text accumulator across all agent CLIs."""

    status: str = "Thinking"
    detail: str = ""
    final_text: str = ""
    last_assistant_text: str = ""
    stream_text: str = ""
    stream_thinking: str = ""
    fallback_lines: list[str] = field(default_factory=list)
    usage: RunUsage = field(default_factory=RunUsage)

    def resolved_final_text(self) -> str:
        """Return the best final assistant text observed during the run."""
        if self.final_text.strip():
            return self.final_text
        if self.last_assistant_text.strip():
            return self.last_assistant_text
        if self.fallback_lines:
            return "\n".join(self.fallback_lines)
        return ""


def apply_event(state: ProgressState, event: dict[str, Any]) -> bool:
    """Fold one NDJSON agent event into ``state``; returns True if the display should refresh."""
    extract_usage(state.usage, event)
    kind = event.get("type")
    if not isinstance(kind, str):
        return False

    # Claude / Agy / Gemini init events
    if kind in ("system", "init"):
        subtype = event.get("subtype")
        if kind == "system" and subtype not in (None, "init"):
            return False
        model = event.get("model")
        state.status = "Thinking"
        state.detail = str(model) if isinstance(model, str) and model else ""
        return True

    # Claude streaming token deltas (if enabled by CLI)
    if kind == "stream_event":
        inner = event.get("event")
        if not isinstance(inner, dict):
            return False
        if inner.get("type") == "content_block_delta":
            delta = inner.get("delta")
            if isinstance(delta, dict):
                dtype = delta.get("type")
                if dtype == "thinking_delta" and isinstance(delta.get("thinking"), str):
                    state.stream_thinking += delta["thinking"]
                    state.status = "Thinking"
                    state.detail = state.stream_thinking
                    return True
                if dtype == "text_delta" and isinstance(delta.get("text"), str):
                    state.stream_text += delta["text"]
                    state.last_assistant_text = state.stream_text
                    state.status = "Responding"
                    state.detail = state.stream_text
                    return True
        return False

    # Claude / Agy assistant messages
    if kind == "assistant":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else event.get("content")
        if isinstance(content, str) and content.strip():
            state.last_assistant_text = content
            state.status = "Responding"
            state.detail = content
            return True
        if not isinstance(content, list):
            return False
        changed = False
        text_parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "thinking" and isinstance(block.get("thinking"), str):
                state.status = "Thinking"
                state.detail = block["thinking"]
                changed = True
            elif btype == "tool_use" and isinstance(block.get("name"), str):
                label = _format_tool_label(block["name"])
                state.status = f"Running {label}"
                state.detail = _summarize_tool_input(block["name"], block.get("input"))
                changed = True
            elif btype == "text" and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
        if text_parts:
            joined = "\n".join(text_parts)
            state.last_assistant_text = joined
            if not changed:
                state.status = "Responding"
                state.detail = joined
                changed = True
        return changed

    # Claude / Agy tool results carried on user turns
    if kind == "user":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            return False
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                state.status = "Thinking"
                state.detail = _summarize_tool_result(block.get("content"))
                return True
        return False

    # Gemini / generic tool_use & tool_result
    if kind == "tool_use":
        raw_name = event.get("tool_name") or event.get("name") or "tool"
        label = _format_tool_label(str(raw_name))
        state.status = f"Running {label}"
        state.detail = _summarize_tool_input(
            str(raw_name), event.get("parameters") or event.get("input")
        )
        return True

    if kind == "tool_result":
        state.status = "Thinking"
        state.detail = _summarize_tool_result(event.get("output") or event.get("content"))
        return True

    # Gemini streaming messages
    if kind == "message":
        if event.get("role") != "assistant":
            return False
        content = event.get("content")
        if not isinstance(content, str):
            return False
        if event.get("delta"):
            state.stream_text += content
        else:
            state.stream_text = content
        state.last_assistant_text = state.stream_text
        state.status = "Responding"
        state.detail = state.stream_text
        return True

    # Codex thread/turn/item events
    if kind in ("thread.started", "turn.started"):
        state.status = "Thinking"
        return True

    if kind in ("item.started", "item.updated", "item.completed"):
        item = event.get("item")
        if not isinstance(item, dict):
            return False
        itype = item.get("type")
        if itype == "reasoning":
            text = item.get("text")
            state.status = "Thinking"
            if isinstance(text, str):
                state.detail = text
            return True
        if itype in ("mcp_tool_call", "command_execution", "tool_call"):
            raw_name = item.get("tool") or item.get("name") or item.get("command") or itype
            label = _format_tool_label(str(raw_name))
            state.status = f"Running {label}" if kind != "item.completed" else "Thinking"
            detail = _summarize_tool_input(
                str(raw_name), item.get("arguments") or item.get("input")
            )
            if not detail and isinstance(item.get("aggregated_output"), str):
                detail = item["aggregated_output"].strip()
            if detail:
                state.detail = detail
            return True
        if itype == "agent_message":
            text = item.get("text")
            if isinstance(text, str):
                state.last_assistant_text = text
                state.status = "Responding"
                state.detail = text
                return True
        return False

    # Terminal result events (Claude / Gemini / Agy)
    if kind == "result":
        for key in ("result", "response", "text"):
            val = event.get(key)
            if isinstance(val, str) and val.strip():
                state.final_text = val
                break
        return False

    # Non-JSON plain-text fallback lines wrapped by rio.api.parse_json_line
    if kind == "rio.stdout":
        text = event.get("text")
        if isinstance(text, str) and text.strip():
            state.fallback_lines.append(text)
            state.status = "Working"
            state.detail = text
            return True
        return False

    return False


def render_lines(
    state: ProgressState,
    *,
    elapsed_s: float,
    columns: int = DEFAULT_COLUMNS,
    max_body_lines: int = MAX_BODY_LINES,
) -> list[str]:
    """Format the ephemeral thinking block as display-width-clipped lines."""
    width = max(20, columns - 1)
    header = clip_width(f"{state.status} ({int(elapsed_s)}s)", width)
    lines = [header]
    if state.detail:
        raw_body = [
            sanitize_line(raw).strip()
            for raw in state.detail.splitlines()
            if sanitize_line(raw).strip()
        ]
        for body_line in raw_body[-max_body_lines:]:
            lines.append(clip_width(f"  {body_line}", width))
    return lines


def _erase_sequence(drawn_lines: int) -> str:
    if drawn_lines <= 0:
        return ""
    return _CLEAR_LINE + (_UP_AND_CLEAR * (drawn_lines - 1))


class ProgressDisplay:
    """Thread-safe ephemeral thinking block on stderr that erases itself cleanly."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        columns: int | None = None,
        tick_interval_s: float = TICK_INTERVAL_S,
    ) -> None:
        self._stream = sys.stderr if stream is None else stream
        self._columns = columns
        self._tick_interval_s = tick_interval_s
        self.state = ProgressState()
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._drawn_lines = 0
        self._cursor_hidden = False
        self._stop = threading.Event()
        self._ticker: threading.Thread | None = None

    @property
    def drawn_lines(self) -> int:
        with self._lock:
            return self._drawn_lines

    @property
    def final_text(self) -> str:
        with self._lock:
            return self.state.resolved_final_text()

    @property
    def usage(self) -> RunUsage:
        with self._lock:
            return self.state.usage

    @property
    def elapsed_s(self) -> float:
        with self._lock:
            return max(0.0, time.monotonic() - self._started)

    def _terminal_columns(self) -> int:
        if self._columns is not None:
            return self._columns
        return shutil.get_terminal_size((DEFAULT_COLUMNS, 24)).columns

    def _draw_locked(self) -> None:
        elapsed = time.monotonic() - self._started
        lines = render_lines(self.state, elapsed_s=elapsed, columns=self._terminal_columns())
        prefix = _erase_sequence(self._drawn_lines)
        if not self._cursor_hidden:
            prefix = _HIDE_CURSOR + prefix
            self._cursor_hidden = True
        body = "\n".join(f"{_DIM}{line}{_RESET}" for line in lines)
        self._stream.write(prefix + body)
        self._stream.flush()
        self._drawn_lines = len(lines)

    def start(self) -> None:
        """Render the initial thinking block and start the elapsed-time ticker."""
        with self._lock:
            self._started = time.monotonic()
            self._stop.clear()
            self._draw_locked()
        if self._tick_interval_s > 0:

            def _tick() -> None:
                while not self._stop.wait(self._tick_interval_s):
                    with self._lock:
                        if self._stop.is_set():
                            return
                        self._draw_locked()

            self._ticker = threading.Thread(target=_tick, name="rio-progress", daemon=True)
            self._ticker.start()

    def on_event(self, event: dict[str, Any]) -> None:
        """Consume one NDJSON event and redraw the ephemeral block in place."""
        with self._lock:
            changed = apply_event(self.state, event)
            if changed and not self._stop.is_set():
                self._draw_locked()

    def clear(self) -> None:
        """Stop the ticker, erase the entire thinking block, and restore the cursor."""
        self._stop.set()
        if self._ticker is not None and self._ticker.is_alive():
            self._ticker.join(timeout=1.0)
            self._ticker = None
        with self._lock:
            seq = _erase_sequence(self._drawn_lines)
            if self._cursor_hidden:
                seq += _SHOW_CURSOR
                self._cursor_hidden = False
            if seq:
                self._stream.write(seq)
                self._stream.flush()
            self._drawn_lines = 0

    def __enter__(self) -> ProgressDisplay:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.clear()


class DefaultCliUi:
    """Default human-mode CLI UI: ephemeral stderr thinking block + final text + dimmed footer."""

    def __init__(
        self,
        *,
        columns: int | None = None,
        tick_interval_s: float = TICK_INTERVAL_S,
    ) -> None:
        self._columns = columns
        self._tick_interval_s = tick_interval_s
        self._display: ProgressDisplay | None = None
        self._stream: TextIO = sys.stderr

    def start(self, info: RunUiStart) -> None:
        self._stream = info.stream
        self._display = ProgressDisplay(
            info.stream,
            columns=self._columns,
            tick_interval_s=self._tick_interval_s,
        )
        self._display.start()

    def on_event(self, event: dict[str, Any]) -> None:
        if self._display is not None:
            self._display.on_event(event)

    def finish(self, info: RunUiFinish) -> None:
        if self._display is not None:
            self._display.clear()
            self._display = None
        if info.interrupted:
            return
        if info.text:
            print(info.text.rstrip("\n"))
        if info.footer:
            self._stream.write(f"{_DIM}{info.footer}{_RESET}\n")
            self._stream.flush()
        if info.returncode and info.stderr.strip():
            self._stream.write(info.stderr)
            if not info.stderr.endswith("\n"):
                self._stream.write("\n")
            self._stream.flush()
