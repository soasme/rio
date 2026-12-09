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
import re
import subprocess
import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from rio._util import append_private_jsonl, kill_process_group
from rio.inbox import EventInbox, EventPriority
from rio.snapshots import RestoreResult, SnapshotRecord, SnapshotStore

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime

API_VERSION = 1
MAX_CONTINUATIONS = 8
RESERVED_VFS_NAMESPACES = frozenset(
    {
        "fs",
        "dev",
        "env",
        "cmd",
        "proc",
        "net",
        "srv",
        "mnt",
        "doc",
        "mcp",
        "skills",
        "inbox",
        "ext",
    }
)
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

ToolExposure = Literal["codemode", "direct", "hidden"]
RuntimeMode = Literal["run", "mcp", "acp", "command"]
FlagType = Literal["bool", "str"]
EventName = Literal[
    "before_run",
    "run_start",
    "run_end",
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


class BeforeRunEvent(BaseModel):
    task: str
    agent: str
    model: str | None = None
    cwd: Path
    system_prompt: str
    env: dict[str, str] = Field(default_factory=dict)
    iteration: int = 0


class BeforeRunResult(BaseModel):
    task: str | None = None
    system_prompt: str | None = None
    append_system: str | None = None
    env: dict[str, str] | None = None
    block: bool = False
    reason: str = ""


class RunStartEvent(BaseModel):
    task: str
    agent: str
    model: str | None = None
    cwd: Path
    run_id: str
    iteration: int = 0


class RunEndEvent(BaseModel):
    task: str
    agent: str
    model: str | None = None
    cwd: Path
    run_id: str
    returncode: int
    cancelled: bool = False
    iteration: int = 0


class RunEndResult(BaseModel):
    """Return ``continue_task`` to trigger one bounded follow-up workflow iteration."""

    continue_task: str | None = None


class SessionStartEvent(BaseModel):
    cwd: Path
    run_id: str
    out_dir: Path


class SessionShutdownEvent(BaseModel):
    cwd: Path
    run_id: str


class BeforePythonEvent(BaseModel):
    code: str
    timeout_s: int
    call_num: int


class BeforePythonResult(BaseModel):
    code: str | None = None
    timeout_s: int | None = None
    block: bool = False
    reason: str = ""


class AfterPythonEvent(BaseModel):
    code: str
    output: str
    is_error: bool
    call_num: int


class AfterPythonResult(BaseModel):
    output: str | None = None
    is_error: bool | None = None


class BeforeCmdEvent(BaseModel):
    command: str
    timeout_s: int


class BeforeCmdResult(BaseModel):
    command: str | None = None
    timeout_s: int | None = None
    block: bool = False
    reason: str = ""


class AfterCmdEvent(BaseModel):
    job_id: str
    command: str
    status: str
    returncode: int | None = None
    out_path: Path


class BeforeMcpEvent(BaseModel):
    server: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class BeforeMcpResult(BaseModel):
    arguments: dict[str, Any] | None = None
    block: bool = False
    reason: str = ""


class AfterMcpEvent(BaseModel):
    server: str
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: Any = None
    is_error: bool = False


class AfterMcpResult(BaseModel):
    result: Any = None
    replace_result: bool = False
    is_error: bool | None = None


class InboxHookEvent(BaseModel):
    event_id: str
    source: str
    kind: str
    sender: str
    priority: str
    body: str
    data: dict[str, Any] = Field(default_factory=dict)


class InboxHookResult(BaseModel):
    body: str | None = None
    suppress: bool = False


# =============================================================================
# Capability Definitions
# =============================================================================


class ToolAnnotations(BaseModel):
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


class ToolInfo(BaseModel):
    """Serializable metadata describing one registered extension tool."""

    name: str
    description: str
    input_schema: dict[str, Any] = Field(default_factory=dict)
    exposure: ToolExposure = "codemode"
    annotations: ToolAnnotations = Field(default_factory=ToolAnnotations)
    extension: str = ""


class ToolDefinition(BaseModel):
    """Callable tool registered by an extension."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    description: str
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )
    execute: Callable[[dict[str, Any], ExtensionContext], Any]
    exposure: ToolExposure = "codemode"
    annotations: ToolAnnotations = Field(default_factory=ToolAnnotations)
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


class VfsProvider(BaseModel):
    """Custom virtual namespace mounted under ``/mnt/<namespace>/``."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    namespace: str
    description: str
    read: Callable[[list[str], bool, ExtensionContext], str]
    write: Callable[[list[str], str, ExtensionContext], str] | None = None
    extension: str = ""


class FlagDefinition(BaseModel):
    """Custom CLI flag registered by an extension."""

    name: str
    flag_type: FlagType = "bool"
    default: bool | str = False
    description: str = ""
    extension: str = ""

    @model_validator(mode="after")
    def _default_matches_type(self) -> FlagDefinition:
        if self.flag_type == "bool" and not isinstance(self.default, bool):
            raise ValueError(f"bool flag {self.name!r} requires a bool default")
        if self.flag_type == "str" and not isinstance(self.default, str):
            raise ValueError(f"str flag {self.name!r} requires a str default")
        return self


class CommandDefinition(BaseModel):
    """Custom workflow command invoked via ``rio ext run <name>``."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    description: str = ""
    handler: Callable[[list[str], ExtensionContext], int | None]
    extension: str = ""


class EntryRecord(BaseModel):
    """One durable non-context session entry in ``entries.jsonl``."""

    ts: str
    custom_type: str
    data: dict[str, Any] = Field(default_factory=dict)
    extension: str = ""


class ExecResult(BaseModel):
    """Result of running a host command from an extension via ``ctx.exec()``."""

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


class AgentRunResult(BaseModel):
    """Result of invoking a bare agent loop via ``ctx.run_agent()``."""

    returncode: int
    run_dir: Path
    snapshot_id: str | None = None


class ExtensionInfo(BaseModel):
    """Summary of one loaded extension module."""

    name: str
    source: str
    api_version: int = API_VERSION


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
    ) -> None:
        self.cwd = cwd.resolve()
        self.run_dir = run_dir.resolve()
        self.run_id = run_id
        self.mode = mode
        self._runtime = runtime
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
        append_private_jsonl(self.run_dir / "entries.jsonl", record.model_dump())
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
                rec = EntryRecord.model_validate(json.loads(raw_line))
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
            text=True,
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

    def run_agent(
        self,
        task: str,
        *,
        agent: str = "claude",
        model: str | None = None,
        cwd: Path | None = None,
        snapshot: bool = False,
        append_system: str = "",
    ) -> AgentRunResult:
        """Run a bare ADE loop as a sub-workflow step."""
        if self._agent_runner is None:
            raise ExtensionError("run_agent() is not available in this runtime mode")
        return self._agent_runner(
            task=task,
            agent=agent,
            model=model,
            cwd=(cwd or self.cwd).resolve(),
            snapshot=snapshot,
            append_system=append_system,
        )
