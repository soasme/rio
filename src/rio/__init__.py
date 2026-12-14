"""Rio: run agent CLIs headless with Small Python codemode over MCP and ACP.

Stable Library API (``API_VERSION = 1``)::

    import rio

    # 1. Run an agent CLI headless (compact or streaming JSON events)
    result = rio.run("Summarize README.md", agent="claude", output_format="json")

    # 2. Run Small Python codemode directly with Plan 9 OAFS v1 mounted at /
    with rio.Session(cwd=".") as session:
        code_result = session.exec('print(open("/dev/osversion").read().strip())')

Core submodules remain directly importable for lower-level embedding:
``rio.tools``, ``rio.vfs``, ``rio.cmd``, ``rio.net``, ``rio.inbox``,
``rio.snapshots``, ``rio.extensions``, ``rio.mcp``, ``rio.mcp_client``,
``rio.acp``, ``rio.agents``, ``rio.cli``.
"""

from __future__ import annotations

from rio.agents import (
    AGENT_SPECS,
    OUTPUT_FORMATS,
    AgentName,
    AgentSpec,
    Launch,
    OutputFormat,
    Run,
    ThinkingLevel,
    validate_agent_thinking,
    validate_output_format,
)
from rio.api import (
    API_VERSION,
    RunResult,
    Session,
    exec_code,
    list_runs,
    parse_json_line,
    run,
    runs_dir,
    steer,
)
from rio.extensions import (
    CliUi,
    CliUiProvider,
    CmdBackend,
    CmdHandle,
    CmdStartRequest,
    ExecutionBackend,
    ExtensionAPI,
    ExtensionBlockedError,
    ExtensionContext,
    ExtensionError,
    ExtensionRuntime,
    FinalOutputEvent,
    FinalOutputResult,
    NetBackend,
    RunDefaults,
    RunUiFinish,
    RunUiStart,
    RunUsage,
    ToolDefinition,
    WorkspaceBackend,
)
from rio.inbox import ActiveRun, EventRecord
from rio.mcp_client import McpServerConfig
from rio.net import NetPolicy
from rio.prompts import PromptTemplate, list_prompts, load_prompt, render_prompt, substitute_prompt
from rio.sessions import (
    SessionHistory,
    SessionRecord,
    list_sessions,
    load_session_history,
    resolve_session,
)
from rio.snapshots import (
    RestoreResult,
    SnapshotConflictError,
    SnapshotError,
    SnapshotRecord,
    SnapshotStore,
)
from rio.telemetry import (
    NOOP_TELEMETRY,
    InMemoryTelemetry,
    RecordedEvent,
    RecordedSpan,
    TelemetryContext,
    TelemetrySpan,
)
from rio.tools import CodeResult
from rio.version import current_version

__version__ = current_version()

__all__ = [
    "AGENT_SPECS",
    "API_VERSION",
    "NOOP_TELEMETRY",
    "OUTPUT_FORMATS",
    "ActiveRun",
    "AgentName",
    "AgentSpec",
    "CliUi",
    "CliUiProvider",
    "CmdBackend",
    "CmdHandle",
    "CmdStartRequest",
    "CodeResult",
    "EventRecord",
    "ExecutionBackend",
    "ExtensionAPI",
    "ExtensionBlockedError",
    "ExtensionContext",
    "ExtensionError",
    "ExtensionRuntime",
    "FinalOutputEvent",
    "FinalOutputResult",
    "InMemoryTelemetry",
    "Launch",
    "McpServerConfig",
    "NetBackend",
    "NetPolicy",
    "OutputFormat",
    "PromptTemplate",
    "RecordedEvent",
    "RecordedSpan",
    "RestoreResult",
    "Run",
    "RunDefaults",
    "RunResult",
    "RunUiFinish",
    "RunUiStart",
    "RunUsage",
    "Session",
    "SessionHistory",
    "SessionRecord",
    "SnapshotConflictError",
    "SnapshotError",
    "SnapshotRecord",
    "SnapshotStore",
    "TelemetryContext",
    "TelemetrySpan",
    "ThinkingLevel",
    "ToolDefinition",
    "WorkspaceBackend",
    "__version__",
    "exec_code",
    "list_prompts",
    "list_runs",
    "list_sessions",
    "load_prompt",
    "load_session_history",
    "parse_json_line",
    "render_prompt",
    "resolve_session",
    "run",
    "runs_dir",
    "steer",
    "substitute_prompt",
    "validate_agent_thinking",
    "validate_output_format",
]
