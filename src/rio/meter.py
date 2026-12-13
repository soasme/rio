"""Run meter: context size, tokens, cost, and elapsed time shown to the model.

``rio run`` feeds agent CLI events into a ``Meter`` and writes ``meter.json`` in the
run dir. ``rio mcp`` reads it and appends one ``[meter]`` line to each ``python``
result, so the model sees what its work costs and can manage it.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rio._util import write_private_bytes
from rio.extensions.types import RunUsage

METER_FILE = "meter.json"


def _nonneg_int(data: dict[str, Any], key: str) -> int:
    val = data.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0


@dataclass
class Meter:
    """Running totals for one agent run."""

    started_at: float = field(default_factory=time.time)
    input_tokens: int = 0
    output_tokens: int = 0
    context_tokens: int | None = None
    cost_usd: float | None = None
    model: str | None = None
    _seen: set[str] = field(default_factory=set, repr=False)

    def ingest_event(self, event: dict[str, Any]) -> bool:
        """Update totals from one agent CLI event; return whether anything changed."""
        before = self.to_dict()
        kind = event.get("type")
        message = event.get("message")
        if kind == "assistant" and isinstance(message, dict):
            self._ingest_message(message)
        elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
            inp = _nonneg_int(usage, "input_tokens")
            self.input_tokens += inp
            self.output_tokens += _nonneg_int(usage, "output_tokens")
            self.context_tokens = inp or self.context_tokens
        elif event.get("event") == "step_update" and isinstance(event.get("step_update"), dict):
            self._ingest_agy_step(event["step_update"])
        raw_model = event.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            self.model = raw_model.strip()
        cost = event.get("total_cost_usd")
        if isinstance(cost, int | float) and not isinstance(cost, bool) and cost >= 0:
            self.cost_usd = float(cost)
        return self.to_dict() != before

    def _ingest_message(self, message: dict[str, Any]) -> None:
        model = message.get("model")
        if isinstance(model, str) and model.strip():
            self.model = model.strip()
        usage = message.get("usage")
        msg_id = message.get("id")
        if not isinstance(usage, dict) or not isinstance(msg_id, str) or msg_id in self._seen:
            return
        self._seen.add(msg_id)
        context = (
            _nonneg_int(usage, "input_tokens")
            + _nonneg_int(usage, "cache_read_input_tokens")
            + _nonneg_int(usage, "cache_creation_input_tokens")
        )
        self.input_tokens += context
        self.output_tokens += _nonneg_int(usage, "output_tokens")
        self.context_tokens = context

    def _ingest_agy_step(self, step: dict[str, Any]) -> None:
        if step.get("step_type") != "agent_response" or step.get("state") != "DONE":
            return
        usage = step.get("usage")
        step_index = step.get("step_index")
        if (
            not isinstance(usage, dict)
            or not isinstance(step_index, int)
            or isinstance(step_index, bool)
        ):
            return
        step_id = f"agy:{step_index}"
        if step_id in self._seen:
            return
        self._seen.add(step_id)
        context = (
            _nonneg_int(usage, "input_tokens")
            + _nonneg_int(usage, "cache_read_tokens")
            + _nonneg_int(usage, "cache_write_tokens")
        )
        self.input_tokens += context
        self.output_tokens += _nonneg_int(usage, "output_tokens")
        self.context_tokens = context

    def to_dict(self) -> dict[str, Any]:
        cost, estimated = RunUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cost_usd=self.cost_usd,
            model=self.model,
        ).resolved_cost()
        return {
            "started_at": self.started_at,
            "context_tokens": self.context_tokens,
            "tokens": self.input_tokens + self.output_tokens,
            "cost_usd": cost,
            "cost_estimated": estimated,
        }

    def write(self, run_dir: Path) -> None:
        """Replace ``run_dir/meter.json`` atomically so readers never see a partial file."""
        tmp = run_dir / f".{METER_FILE}.tmp"
        write_private_bytes(tmp, json.dumps(self.to_dict()).encode())
        os.replace(tmp, run_dir / METER_FILE)


def read_meter(run_dir: Path) -> dict[str, Any] | None:
    """Return the run's meter, or ``None`` outside ``rio run`` or when unreadable."""
    with suppress(OSError, ValueError):
        data = json.loads((run_dir / METER_FILE).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("started_at"), int | float):
            return data
    return None


def _count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _elapsed(seconds: float) -> str:
    s = int(max(0.0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{s % 3600 // 60:02d}m"


def format_meter(call_num: int, data: dict[str, Any], now: float | None = None) -> str:
    """One line: call number, context size, tokens and cost so far, elapsed time."""
    parts = [f"call {call_num}"]
    context = data.get("context_tokens")
    if isinstance(context, int) and context > 0:
        parts.append(f"context {_count(context)}")
    tokens = data.get("tokens")
    if isinstance(tokens, int) and tokens > 0:
        parts.append(f"{_count(tokens)} tokens")
    cost = data.get("cost_usd")
    if isinstance(cost, int | float) and not isinstance(cost, bool):
        parts.append(f"{'~' if data.get('cost_estimated') else ''}${cost:.2f}")
    current = time.time() if now is None else now
    parts.append(_elapsed(current - float(data["started_at"])))
    return f"[meter: {' | '.join(parts)}]"
