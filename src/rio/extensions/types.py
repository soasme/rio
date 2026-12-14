"""Stable, typed public contracts for Rio's Extension API (v1).

Rio uses coding agent CLIs (Claude Code, Codex, Gemini, Antigravity) as bare
LLM loops and exposes one versioned Python Extension API around the runtime:

- Lifecycle hooks (``before_run``, ``run_start``, ``run_end``, ``session_start``,
  ``session_shutdown``, ``before_python``, ``after_python``, ``before_cmd``,
  ``after_cmd``, ``before_mcp``, ``after_mcp``, ``inbox_event``)
- Custom virtual filesystems under ``/mnt/<namespace>/``
- Custom tools (``codemode`` under ``/mnt/ext/<tool>``, ``direct`` in MCP
  ``tools/list``, or ``hidden``)
- Dynamic external MCP server registration
- Workflow commands (``rio ext run <cmd>``) and CLI flags (``rio run --<flag>``)
- Durable non-context session entries and inter-extension event bus
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TextIO, get_args

from rio._util import CallScope, append_private_jsonl, kill_process_group
from rio.inbox import EventInbox, EventPriority
from rio.snapshots import RestoreResult, SnapshotRecord, SnapshotStore

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime

API_VERSION = 1
MAX_CONTINUATIONS = 8
MAX_NESTED_TOOL_DEPTH = 16
RESERVED_VFS_NAMESPACES = frozenset(
    {"dev", "env", "cmd", "net", "mnt", "tmp", "mcp", "skills", "inbox", "ext", "scratch"}
)
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

ToolExposure = Literal["codemode", "direct", "hidden"]
RuntimeMode = Literal["run", "mcp", "acp", "command"]
FlagType = Literal["bool", "str"]
EventName = Literal[
    "before_run",
    "run_start",
    "run_end",
    "final_output",
    "session_start",
    "session_shutdown",
    "before_python",
    "after_python",
    "before_cmd",
    "after_cmd",
    "before_mcp",
    "after_mcp",
    "inbox_event",
]
VALID_EVENTS = frozenset(get_args(EventName))


class ExtensionError(RuntimeError):
    """Raised when an extension cannot be loaded or registers an invalid capability."""


class ExtensionBlockedError(PermissionError):
    """Raised when an extension guard blocks an operation (fail-closed)."""


def valid_name(name: str) -> bool:
    """Return True if ``name`` is a safe extension/tool/namespace/flag identifier."""
    return isinstance(name, str) and bool(NAME_RE.fullmatch(name))


# =============================================================================
# Lifecycle Events & Results
# =============================================================================


def _check_opt_str(value: Any, name: str) -> None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{name} must be a string or None")


def _check_opt_int(value: Any, name: str) -> None:
    if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
        raise ValueError(f"{name} must be an integer or None")


def _check_opt_bool(value: Any, name: str) -> None:
    if value is not None and not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean or None")


def _check_bool(value: Any, name: str) -> None:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")


def _check_str(value: Any, name: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")


def _from_mapping(cls: type[Any], data: Any, allowed: frozenset[str]) -> Any:
    if isinstance(data, cls):
        return data
    if not isinstance(data, Mapping):
        raise ValueError(f"Expected {cls.__name__} or dict, got {type(data).__name__}")
    unknown = set(data) - allowed
    if unknown:
        raise ValueError(f"Unknown field(s) for {cls.__name__}: {sorted(unknown)}")
    return cls(**data)


@dataclass
class BeforeRunEvent:
    task: str
    agent: str
    cwd: Path
    system_prompt: str
    model: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    iteration: int = 0


@dataclass
class BeforeRunResult:
    task: str | None = None
    system_prompt: str | None = None
    append_system: str | None = None
    env: dict[str, str] | None = None
    block: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        _check_opt_str(self.task, "task")
        _check_opt_str(self.system_prompt, "system_prompt")
        _check_opt_str(self.append_system, "append_system")
        if self.env is not None and (
            not isinstance(self.env, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in self.env.items())
        ):
            raise ValueError("env must be a dict of strings or None")
        _check_bool(self.block, "block")
        _check_str(self.reason, "reason")

    @classmethod
    def from_dict(cls, data: Any) -> BeforeRunResult:
        return _from_mapping(
            cls,
            data,
            frozenset({"task", "system_prompt", "append_system", "env", "block", "reason"}),
        )


@dataclass
class RunStartEvent:
    task: str
    agent: str
    cwd: Path
    run_id: str
    model: str | None = None
    iteration: int = 0


@dataclass
class RunEndEvent:
    task: str
    agent: str
    cwd: Path
    run_id: str
    returncode: int
    model: str | None = None
    cancelled: bool = False
    iteration: int = 0


@dataclass
class RunEndResult:
    """Return ``continue_task`` to trigger one bounded follow-up workflow iteration."""

    continue_task: str | None = None

    def __post_init__(self) -> None:
        _check_opt_str(self.continue_task, "continue_task")

    @classmethod
    def from_dict(cls, data: Any) -> RunEndResult:
        return _from_mapping(cls, data, frozenset({"continue_task"}))


def _opt_nonneg_int(obj: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    return None


def _opt_nonneg_float(obj: dict[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = obj.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            fval = float(val)
            if math.isfinite(fval) and fval >= 0.0:
                return fval
    return None


# Fallback USD per 1M (input, output) token estimates when an agent CLI omits exact cost.
_MODEL_PRICE_PER_M: tuple[tuple[str, tuple[float, float]], ...] = (
    ("claude-opus", (15.0, 75.0)),
    ("opus", (15.0, 75.0)),
    ("claude-sonnet", (3.0, 15.0)),
    ("sonnet", (3.0, 15.0)),
    ("claude-haiku", (0.8, 4.0)),
    ("haiku", (0.8, 4.0)),
    ("gpt-5", (2.5, 10.0)),
    ("codex", (1.5, 6.0)),
    ("o3", (2.0, 8.0)),
    ("gemini-2.5-pro", (1.25, 10.0)),
    ("gemini-2.5-flash", (0.15, 0.60)),
)


def _model_rates(model: str | None) -> tuple[float, float] | None:
    if not model:
        return None
    low = model.strip().lower()
    for token, rates in _MODEL_PRICE_PER_M:
        if token in low:
            return rates
    return None


@dataclass
class RunUsage:
    """Token, cost, and duration metrics reported by the agent CLI (``None`` when unavailable)."""

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    session_id: str | None = None
    model: str | None = None
    api_duration_ms: int | None = None
    duration_ms: int | None = None

    @property
    def effective_total_tokens(self) -> int | None:
        """Return explicit ``total_tokens`` or sum of input + output tokens when known."""
        if self.total_tokens is not None:
            return self.total_tokens
        if self.input_tokens is not None or self.output_tokens is not None:
            return (self.input_tokens or 0) + (self.output_tokens or 0)
        return None

    @property
    def api_duration_s(self) -> float | None:
        """API duration in seconds, if reported by the agent CLI."""
        return None if self.api_duration_ms is None else self.api_duration_ms / 1000.0

    def resolved_cost(self, model: str | None = None) -> tuple[float | None, bool]:
        """Return ``(cost_usd, is_estimated)`` using exact CLI cost or token-rate estimate."""
        if self.cost_usd is not None:
            return self.cost_usd, False
        rates = _model_rates(model or self.model)
        if rates is None:
            return None, False
        if self.input_tokens is None and self.output_tokens is None:
            if self.total_tokens is None:
                return None, False
            return (self.total_tokens * rates[0]) / 1_000_000.0, True
        inp = self.input_tokens or 0
        out = self.output_tokens or 0
        return (inp * rates[0] + out * rates[1]) / 1_000_000.0, True

    def _merge_mapping(self, data: dict[str, Any], *, overwrite: bool) -> None:
        inp = _opt_nonneg_int(data, "input_tokens", "promptTokens", "prompt_tokens")
        out = _opt_nonneg_int(data, "output_tokens", "responseTokens", "completion_tokens")
        tot = _opt_nonneg_int(data, "total_tokens", "totalTokens")
        cr = _opt_nonneg_int(
            data, "cache_read_input_tokens", "cached_input_tokens", "cache_read_tokens"
        )
        cw = _opt_nonneg_int(data, "cache_creation_input_tokens", "cache_write_tokens")
        cost = _opt_nonneg_float(data, "total_cost_usd", "cost_usd", "costUsd")
        api_ms = _opt_nonneg_int(
            data, "duration_api_ms", "api_duration_ms", "latencyMs", "latency_ms"
        )
        dur_ms = _opt_nonneg_int(data, "duration_ms", "durationMs")
        if inp is not None and (overwrite or self.input_tokens is None):
            self.input_tokens = inp
        if out is not None and (overwrite or self.output_tokens is None):
            self.output_tokens = out
        if tot is not None and (overwrite or self.total_tokens is None):
            self.total_tokens = tot
        if cr is not None and (overwrite or self.cache_read_tokens is None):
            self.cache_read_tokens = cr
        if cw is not None and (overwrite or self.cache_write_tokens is None):
            self.cache_write_tokens = cw
        if cost is not None and (overwrite or self.cost_usd is None):
            self.cost_usd = cost
        if api_ms is not None and (overwrite or self.api_duration_ms is None):
            self.api_duration_ms = api_ms
        if dur_ms is not None and (overwrite or self.duration_ms is None):
            self.duration_ms = dur_ms

    def _add_mapping(self, data: dict[str, Any]) -> None:
        inp = _opt_nonneg_int(data, "input_tokens", "promptTokens", "prompt_tokens")
        out = _opt_nonneg_int(data, "output_tokens", "responseTokens", "completion_tokens")
        tot = _opt_nonneg_int(data, "total_tokens", "totalTokens")
        cr = _opt_nonneg_int(
            data, "cache_read_input_tokens", "cached_input_tokens", "cache_read_tokens"
        )
        cw = _opt_nonneg_int(data, "cache_creation_input_tokens", "cache_write_tokens")
        if inp is not None:
            self.input_tokens = (self.input_tokens or 0) + inp
        if out is not None:
            self.output_tokens = (self.output_tokens or 0) + out
        if tot is not None:
            self.total_tokens = (self.total_tokens or 0) + tot
        if cr is not None:
            self.cache_read_tokens = (self.cache_read_tokens or 0) + cr
        if cw is not None:
            self.cache_write_tokens = (self.cache_write_tokens or 0) + cw

    def ingest_event(self, event: dict[str, Any]) -> None:
        """Update session ID, model, tokens, cost, and API duration from one NDJSON event."""
        for key in ("session_id", "thread_id", "conversation_id"):
            sid = event.get(key)
            if isinstance(sid, str) and sid.strip():
                self.session_id = sid.strip()
                break
        raw_model = event.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            self.model = raw_model.strip()
        top_cost = _opt_nonneg_float(event, "total_cost_usd", "cost_usd", "costUsd")
        if top_cost is not None:
            self.cost_usd = top_cost
        top_api_ms = _opt_nonneg_int(
            event, "duration_api_ms", "api_duration_ms", "latencyMs", "latency_ms"
        )
        if top_api_ms is not None:
            self.api_duration_ms = top_api_ms
        top_dur_ms = _opt_nonneg_int(event, "duration_ms", "durationMs")
        if top_dur_ms is not None:
            self.duration_ms = top_dur_ms
        is_summary = event.get("type") in ("result", "turn.completed")
        usage = event.get("usage")
        if isinstance(usage, dict):
            self._merge_mapping(usage, overwrite=is_summary)
        stats = event.get("stats")
        if isinstance(stats, dict):
            self._merge_mapping(stats, overwrite=is_summary)
            models_stats = stats.get("models")
            if isinstance(models_stats, dict) and self.api_duration_ms is None:
                total_lat = 0
                found_lat = False
                for mdata in models_stats.values():
                    if isinstance(mdata, dict) and isinstance(mdata.get("api"), dict):
                        lat = _opt_nonneg_int(mdata["api"], "totalLatencyMs", "latencyMs")
                        if lat is not None:
                            total_lat += lat
                            found_lat = True
                if found_lat:
                    self.api_duration_ms = total_lat
        message = event.get("message")
        if isinstance(message, dict):
            msg_model = message.get("model")
            if isinstance(msg_model, str) and msg_model.strip() and not self.model:
                self.model = msg_model.strip()
            if isinstance(message.get("usage"), dict):
                self._merge_mapping(message["usage"], overwrite=False)
        agy_event = event.get("event")
        if agy_event == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict):
                cid = step.get("conversation_id")
                if isinstance(cid, str) and cid.strip():
                    self.session_id = cid.strip()
                if step.get("step_type") == "agent_response" and step.get("state") == "DONE":
                    step_usage = step.get("usage")
                    if isinstance(step_usage, dict):
                        self._add_mapping(step_usage)
                    dur_s = _opt_nonneg_float(step, "duration_seconds")
                    if dur_s is not None:
                        self.api_duration_ms = (self.api_duration_ms or 0) + round(dur_s * 1000)
        elif agy_event == "result":
            res = event.get("result")
            if isinstance(res, dict):
                cid = res.get("conversation_id")
                if isinstance(cid, str) and cid.strip():
                    self.session_id = cid.strip()
                res_usage = res.get("usage")
                if isinstance(res_usage, dict):
                    self._merge_mapping(res_usage, overwrite=True)
                dur_s = _opt_nonneg_float(res, "duration_seconds")
                if dur_s is not None:
                    self.duration_ms = round(dur_s * 1000)

    def to_dict(self) -> dict[str, Any]:
        est_cost, is_est = self.resolved_cost()
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "total_tokens": self.effective_total_tokens,
            "cost_usd": self.cost_usd,
            "estimated_cost_usd": round(est_cost, 6) if est_cost is not None else None,
            "cost_estimated": is_est,
            "api_duration_ms": self.api_duration_ms,
            "duration_ms": self.duration_ms,
            "model": self.model,
            "session_id": self.session_id,
        }


@dataclass
class FinalOutputEvent:
    """Composable human-mode final output event before printing status bar and text."""

    text: str
    status_bar: str
    run_id: str
    run_dir: Path
    agent: str
    returncode: int
    model: str | None = None
    snapshot_id: str | None = None
    duration_s: float = 0.0
    api_duration_s: float | None = None
    usage: RunUsage = field(default_factory=RunUsage)


@dataclass
class FinalOutputResult:
    """Optional overrides for the final text and/or status bar printed by ``rio run``."""

    text: str | None = None
    status_bar: str | None = None

    def __post_init__(self) -> None:
        _check_opt_str(self.text, "text")
        _check_opt_str(self.status_bar, "status_bar")

    @classmethod
    def from_dict(cls, data: Any) -> FinalOutputResult:
        return _from_mapping(cls, data, frozenset({"text", "status_bar"}))


@dataclass
class RunUiStart:
    """Context passed when a human-mode ``rio run`` CLI UI starts."""

    task: str
    agent: str
    model: str | None
    thinking: str | None
    cwd: Path
    stream: TextIO
    run_id: str = ""
    run_dir: Path | None = None


@dataclass
class RunUiFinish:
    """Final state passed to a CLI UI when ``rio run`` completes or is interrupted."""

    text: str
    status_bar: str
    run_id: str
    run_dir: Path
    agent: str
    model: str | None
    returncode: int
    snapshot_id: str | None = None
    wall_duration_s: float = 0.0
    api_duration_s: float | None = None
    usage: RunUsage = field(default_factory=RunUsage)
    stderr: str = ""
    interrupted: bool = False


class CliUi(Protocol):
    """Pluggable CLI UI instance controlling progress and final output for one ``rio run``."""

    def start(self, info: RunUiStart) -> None: ...

    def on_event(self, event: dict[str, Any]) -> None: ...

    def finish(self, info: RunUiFinish) -> None: ...


@dataclass
class CliUiProvider:
    """Extension-registered CLI UI factory replacing Rio's default human-mode UI."""

    name: str
    create: Callable[[RunUiStart, ExtensionContext], CliUi]
    description: str = ""
    extension: str = ""

    def __post_init__(self) -> None:
        if not valid_name(self.name):
            raise ValueError(f"Invalid UI name: {self.name!r}")


@dataclass
class SessionStartEvent:
    cwd: Path
    run_id: str
    out_dir: Path


@dataclass
class SessionShutdownEvent:
    cwd: Path
    run_id: str


@dataclass
class BeforePythonEvent:
    code: str
    timeout_s: int
    call_num: int


@dataclass
class BeforePythonResult:
    code: str | None = None
    timeout_s: int | None = None
    block: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        _check_opt_str(self.code, "code")
        _check_opt_int(self.timeout_s, "timeout_s")
        _check_bool(self.block, "block")
        _check_str(self.reason, "reason")

    @classmethod
    def from_dict(cls, data: Any) -> BeforePythonResult:
        return _from_mapping(cls, data, frozenset({"code", "timeout_s", "block", "reason"}))


@dataclass
class AfterPythonEvent:
    code: str
    output: str
    is_error: bool
    call_num: int


@dataclass
class AfterPythonResult:
    output: str | None = None
    is_error: bool | None = None

    def __post_init__(self) -> None:
        _check_opt_str(self.output, "output")
        _check_opt_bool(self.is_error, "is_error")

    @classmethod
    def from_dict(cls, data: Any) -> AfterPythonResult:
        return _from_mapping(cls, data, frozenset({"output", "is_error"}))


@dataclass
class BeforeCmdEvent:
    command: str
    timeout_s: int


@dataclass
class BeforeCmdResult:
    command: str | None = None
    timeout_s: int | None = None
    block: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        _check_opt_str(self.command, "command")
        _check_opt_int(self.timeout_s, "timeout_s")
        _check_bool(self.block, "block")
        _check_str(self.reason, "reason")

    @classmethod
    def from_dict(cls, data: Any) -> BeforeCmdResult:
        return _from_mapping(cls, data, frozenset({"command", "timeout_s", "block", "reason"}))


@dataclass
class AfterCmdEvent:
    job_id: str
    command: str
    status: str
    out_path: Path
    returncode: int | None = None


@dataclass
class BeforeMcpEvent:
    server: str
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class BeforeMcpResult:
    arguments: dict[str, Any] | None = None
    block: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        if self.arguments is not None and not isinstance(self.arguments, dict):
            raise ValueError("arguments must be a dict or None")
        _check_bool(self.block, "block")
        _check_str(self.reason, "reason")

    @classmethod
    def from_dict(cls, data: Any) -> BeforeMcpResult:
        return _from_mapping(cls, data, frozenset({"arguments", "block", "reason"}))


@dataclass
class AfterMcpEvent:
    server: str
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    result: Any = None
    is_error: bool = False


@dataclass
class AfterMcpResult:
    result: Any = None
    replace_result: bool = False
    is_error: bool | None = None

    def __post_init__(self) -> None:
        _check_bool(self.replace_result, "replace_result")
        _check_opt_bool(self.is_error, "is_error")

    @classmethod
    def from_dict(cls, data: Any) -> AfterMcpResult:
        return _from_mapping(cls, data, frozenset({"result", "replace_result", "is_error"}))


@dataclass
class InboxHookEvent:
    event_id: str
    source: str
    kind: str
    sender: str
    priority: str
    body: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class InboxHookResult:
    body: str | None = None
    suppress: bool = False

    def __post_init__(self) -> None:
        _check_opt_str(self.body, "body")
        _check_bool(self.suppress, "suppress")

    @classmethod
    def from_dict(cls, data: Any) -> InboxHookResult:
        return _from_mapping(cls, data, frozenset({"body", "suppress"}))


# =============================================================================
# Capability Definitions
# =============================================================================


@dataclass
class ToolAnnotations:
    """MCP-compatible behavioral hints for extension tools."""

    read_only_hint: bool | None = None
    destructive_hint: bool | None = None
    idempotent_hint: bool | None = None
    open_world_hint: bool | None = None

    def to_mcp(self) -> dict[str, bool]:
        out: dict[str, bool] = {}
        if self.read_only_hint is not None:
            out["readOnlyHint"] = self.read_only_hint
        if self.destructive_hint is not None:
            out["destructiveHint"] = self.destructive_hint
        if self.idempotent_hint is not None:
            out["idempotentHint"] = self.idempotent_hint
        if self.open_world_hint is not None:
            out["openWorldHint"] = self.open_world_hint
        return out


@dataclass
class ToolInfo:
    """Serializable metadata describing one registered extension tool."""

    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    exposure: ToolExposure = "codemode"
    annotations: ToolAnnotations = field(default_factory=ToolAnnotations)
    extension: str = ""


@dataclass
class ToolDefinition:
    """Callable tool registered by an extension."""

    name: str
    description: str
    execute: Callable[[dict[str, Any], ExtensionContext], Any]
    input_schema: dict[str, Any] = field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    exposure: ToolExposure = "codemode"
    annotations: ToolAnnotations = field(default_factory=ToolAnnotations)
    extension: str = ""

    def info(self) -> ToolInfo:
        return ToolInfo(
            name=self.name,
            description=self.description,
            input_schema=self.input_schema,
            exposure=self.exposure,
            annotations=self.annotations,
            extension=self.extension,
        )

    def to_mcp_tool(self) -> dict[str, Any]:
        spec: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        hints = self.annotations.to_mcp()
        if hints:
            spec["annotations"] = hints
        return spec


@dataclass
class VfsProvider:
    """Custom virtual namespace mounted under ``/mnt/<namespace>/``."""

    namespace: str
    description: str
    read: Callable[[list[str], bool, ExtensionContext], str]
    write: Callable[[list[str], str, ExtensionContext], str] | None = None
    extension: str = ""


class CmdHandle(Protocol):
    """Running command handle returned by an extension ``CmdBackend``."""

    @property
    def pid(self) -> int: ...

    def wait(self, timeout_s: float | None = None) -> int: ...

    def kill(self) -> None: ...


@dataclass
class CmdStartRequest:
    """Validated ``/cmd/`` execution request passed to an extension ``CmdBackend``."""

    command: str
    cwd: Path
    rel_cwd: str
    env: dict[str, str]
    timeout_s: int
    out_path: Path
    err_path: Path


@dataclass
class CmdBackend:
    """Extension backend deciding where and how ``/cmd/`` commands run."""

    start: Callable[[CmdStartRequest, ExtensionContext], CmdHandle]
    is_dir: Callable[[str, ExtensionContext], bool] | None = None


@dataclass
class WorkspaceBackend:
    """Extension backend deciding where and how workspace files are read, written, and listed.

    When registered, Small Python does not mount the host workspace directory; every
    workspace ``open()`` routes through these callbacks with containment-checked
    POSIX relative paths (``""`` for workspace root).
    """

    read: Callable[[str, ExtensionContext], bytes]
    write: Callable[[str, bytes, bool, ExtensionContext], None]
    list_dir: Callable[[str, ExtensionContext], list[str]]
    is_dir: Callable[[str, ExtensionContext], bool] | None = None


@dataclass
class NetBackend:
    """Extension backend deciding where and how ``/net/`` requests execute."""

    read: Callable[[list[str], CallScope | None, ExtensionContext], str]
    write: Callable[[list[str], str, CallScope | None, ExtensionContext], str]
    close: Callable[[], None] | None = None


@dataclass
class ExecutionBackend:
    """Pluggable execution backend making OAFS transparent to where work runs.

    Each capability (``cmd``, ``workspace``, ``net``, ``env``) is optional and
    orthogonal; omitted capabilities fall back to Rio's local host runtime.
    """

    name: str
    description: str = ""
    cmd: CmdBackend | None = None
    workspace: WorkspaceBackend | None = None
    net: NetBackend | None = None
    env: Callable[[ExtensionContext], Mapping[str, str]] | None = None
    close: Callable[[], None] | None = None
    extension: str = ""

    def __post_init__(self) -> None:
        if not valid_name(self.name):
            raise ValueError(f"Invalid backend name: {self.name!r}")
        if self.cmd is None and self.workspace is None and self.net is None and self.env is None:
            raise ValueError(
                "ExecutionBackend must provide at least one of cmd, workspace, net, or env"
            )


@dataclass
class FlagDefinition:
    """Custom CLI flag registered by an extension."""

    name: str
    flag_type: FlagType = "bool"
    default: bool | str = False
    description: str = ""
    extension: str = ""

    def __post_init__(self) -> None:
        if self.flag_type not in ("bool", "str"):
            raise ValueError(f"Unsupported flag_type: {self.flag_type!r}")
        if self.flag_type == "bool" and not isinstance(self.default, bool):
            raise ValueError(f"bool flag {self.name!r} requires a bool default")
        if self.flag_type == "str" and not isinstance(self.default, str):
            raise ValueError(f"str flag {self.name!r} requires a str default")


@dataclass
class CommandDefinition:
    """Custom workflow command invoked via ``rio ext run <name>``."""

    name: str
    handler: Callable[[list[str], ExtensionContext], int | None]
    description: str = ""
    extension: str = ""


@dataclass
class EntryRecord:
    """One durable non-context session entry in ``entries.jsonl``."""

    ts: str
    custom_type: str
    data: dict[str, Any] = field(default_factory=dict)
    extension: str = ""

    @classmethod
    def from_dict(cls, data: Any) -> EntryRecord:
        if not isinstance(data, Mapping):
            raise ValueError("EntryRecord must be a JSON object")
        ts = data.get("ts")
        custom_type = data.get("custom_type")
        payload = data.get("data", {})
        extension = data.get("extension", "")
        if not isinstance(ts, str) or not isinstance(custom_type, str):
            raise ValueError("EntryRecord requires string ts and custom_type")
        if not isinstance(payload, dict) or not isinstance(extension, str):
            raise ValueError("Invalid EntryRecord payload or extension")
        return cls(ts=ts, custom_type=custom_type, data=payload, extension=extension)


@dataclass
class ExecResult:
    """Result of running a host command from an extension via ``ctx.exec()``."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


@dataclass
class AgentRunResult:
    """Result of invoking a bare agent loop via ``ctx.run_agent()``."""

    returncode: int
    run_dir: Path
    snapshot_id: str | None = None


@dataclass
class ExtensionInfo:
    """Summary of one loaded extension module."""

    name: str
    source: str
    api_version: int = API_VERSION
    replaceable: bool = False


# =============================================================================
# Event Bus & Extension Context
# =============================================================================


class EventBus:
    """Thread-safe inter-extension pub/sub channel."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subs: dict[str, list[Callable[[Any], None]]] = {}

    def on(self, channel: str, handler: Callable[[Any], None]) -> Callable[[], None]:
        with self._lock:
            self._subs.setdefault(channel, []).append(handler)

        def _unsubscribe() -> None:
            with self._lock:
                listeners = self._subs.get(channel)
                if listeners and handler in listeners:
                    listeners.remove(handler)

        return _unsubscribe

    def emit(self, channel: str, payload: Any = None) -> None:
        with self._lock:
            listeners = list(self._subs.get(channel, ()))
        for handler in listeners:
            with suppress(Exception):
                handler(payload)


@dataclass(frozen=True)
class RunDefaults:
    """Agent run options inherited from the invoking CLI command (e.g. ``rio ext run``)."""

    agent: str = "claude"
    model: str | None = None
    thinking: str | None = None
    verify: str | None = None
    mcp_configs: tuple[Path, ...] = ()
    extensions: tuple[Path, ...] = ()
    extension_flags: dict[str, bool | str] = field(default_factory=dict)


AgentRunner = Callable[..., AgentRunResult]


class ExtensionContext:
    """Live runtime context passed to extension handlers, tools, VFS mounts, and commands."""

    def __init__(
        self,
        *,
        cwd: Path,
        run_dir: Path,
        run_id: str,
        mode: RuntimeMode,
        runtime: ExtensionRuntime,
        inbox: EventInbox | None = None,
        agent_runner: AgentRunner | None = None,
        snapshots_root: Path | None = None,
        flag_overrides: Mapping[str, bool | str] | None = None,
        run_defaults: RunDefaults | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.run_dir = run_dir.resolve()
        self.run_id = run_id
        self.mode = mode
        self._runtime = runtime
        self.run_defaults: RunDefaults = run_defaults if run_defaults is not None else RunDefaults()
        self._inbox = inbox
        self._agent_runner = agent_runner
        self._snapshots_root = snapshots_root
        self._flag_overrides: dict[str, bool | str] = (
            dict(flag_overrides) if flag_overrides is not None else {}
        )

    def get_flag(self, name: str) -> bool | str | None:
        if name in self._flag_overrides:
            return self._flag_overrides[name]
        return self._runtime.get_flag(name)

    def steer(
        self,
        body: str,
        *,
        sender: str = "extension",
        priority: EventPriority = "high",
        data: dict[str, Any] | None = None,
    ) -> bool:
        """Push a steering message into the active run's inbox."""
        if self._inbox is None:
            return False
        self._inbox.push(
            source="system",
            kind="steer",
            sender=sender,
            body=body,
            priority=priority,
            data=data,
        )
        return True

    def append_entry(
        self,
        custom_type: str,
        data: dict[str, Any] | None = None,
        *,
        extension: str = "",
    ) -> EntryRecord:
        """Persist a durable non-context JSONL entry in ``<run_dir>/entries.jsonl``."""
        record = EntryRecord(
            ts=datetime.now(UTC).isoformat(),
            custom_type=custom_type,
            data=data if isinstance(data, dict) else {},
            extension=extension,
        )
        append_private_jsonl(self.run_dir / "entries.jsonl", asdict(record))
        return record

    def read_entries(self, custom_type: str | None = None) -> list[EntryRecord]:
        """Read durable entries from ``<run_dir>/entries.jsonl``."""
        path = self.run_dir / "entries.jsonl"
        if not path.is_file():
            return []
        entries: list[EntryRecord] = []
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            if not raw_line.strip():
                continue
            with suppress(ValueError):
                rec = EntryRecord.from_dict(json.loads(raw_line))
                if custom_type is None or rec.custom_type == custom_type:
                    entries.append(rec)
        return entries

    def exec(
        self,
        command: str | list[str],
        *,
        timeout_s: int = 30,
        cwd: Path | None = None,
    ) -> ExecResult:
        """Run a host subprocess in its own process group with a bounded timeout."""
        argv = ["bash", "-c", command] if isinstance(command, str) else list(command)
        proc = subprocess.Popen(
            argv,
            cwd=(cwd or self.cwd).resolve(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
            return ExecResult(returncode=proc.returncode, stdout=stdout, stderr=stderr)
        except subprocess.TimeoutExpired:
            kill_process_group(proc)
            stdout, stderr = "", ""
            with suppress(subprocess.TimeoutExpired, OSError, ValueError):
                stdout, stderr = proc.communicate(timeout=2)
            return ExecResult(returncode=-9, stdout=stdout, stderr=stderr, timed_out=True)

    def create_snapshot(self, label: str = "") -> SnapshotRecord:
        return SnapshotStore(self.cwd, root=self._snapshots_root).create(label=label)

    def restore_snapshot(self, snapshot_id: str, *, force: bool = False) -> RestoreResult:
        return SnapshotStore(self.cwd, root=self._snapshots_root).restore(snapshot_id, force=force)

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Invoke another registered extension tool with recursion-depth protection."""
        return self._runtime.execute_tool(name, dict(arguments or {}), self)

    def run_agent(
        self,
        task: str,
        *,
        agent: str = "claude",
        model: str | None = None,
        cwd: Path | None = None,
        snapshot: bool = False,
        append_system: str = "",
        output_format: Literal["compact", "json"] = "compact",
    ) -> AgentRunResult:
        """Run a bare ADE loop as a sub-workflow step."""
        if self._agent_runner is None:
            raise ExtensionError("run_agent() is not available in this runtime mode")
        kwargs: dict[str, Any] = {
            "task": task,
            "agent": agent,
            "model": model,
            "cwd": (cwd or self.cwd).resolve(),
            "snapshot": snapshot,
            "append_system": append_system,
        }
        if output_format != "compact":
            kwargs["output_format"] = output_format
        return self._agent_runner(**kwargs)
