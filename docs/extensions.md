# Extensions API (v1)

Rio treats coding agent CLIs (Claude Code, Codex, Gemini CLI, Antigravity) as bare LLM loops: it strips built-in tools and prompts where possible and exposes one stable, typed Python Extension API (`rio.extensions`, `API_VERSION = 1`) around the runtime so workflows work identically across every supported CLI and ACP editor.

## Versioning & Stability

- **Public module**: `rio.extensions` (`API_VERSION = 1`).
- **Entrypoint**: every extension module must export a callable `setup(rio: ExtensionAPI) -> None`.
- **Version check**: modules may declare `EXTENSION_API_VERSION = 1`. If declared and unequal to `API_VERSION`, loading fails with `ExtensionError`.
- **Structured records**: all events, results, capability definitions, and entries are Python `dataclass` types.
- **Identifier grammar**: extension names, tool names, VFS namespaces, workflow command names, and CLI flag names must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`.

## Discovery & Trust Boundary

Rio discovers extensions in deterministic order strictly from user-owned sources:

1. `~/.config/rio/extensions/*.py` (excluding names starting with `_` or `.`) and `~/.config/rio/extensions/<pkg>/__init__.py`, sorted lexicographically.
2. Paths listed under `"extensions": [...]` in `~/.config/rio/config.json`. `rio ext enable NAME` and `rio ext disable NAME` edit this list.
3. Explicit `-e` / `--extension PATH` CLI flags (repeatable on `rio run`, `rio mcp`, `rio acp`, `rio ext`).

An entry in `config.json` or `-e` may also name an installed top-level module, such as a plugin installed with `uv tool install rio --with rio-sandbox` and listed as `"rio_sandbox"`. Rio uses a module name only when no file or directory by that name exists, and searches `sys.path` without the current directory, so a repository cannot plant a module under that name.

Paths are deduplicated by resolved path while preserving first-seen order. Untrusted repository paths (such as `<cwd>/.rio/extensions/`) are **never** auto-loaded. Two extensions with the same name fail to load (`Extension 'foo' is already loaded`) instead of silently replacing each other's tools, mounts, servers, or commands.

> [!IMPORTANT]
> Do not spawn long-lived subprocesses, sockets, or background threads inside `setup(rio)`. Some commands (such as `rio ext list`) load extensions without starting a session. Start session resources in `session_start` and release them in an idempotent `session_shutdown` handler.

## `ExtensionAPI` Reference

| Method / Property | Signature | Rules & Guarantees |
| --- | --- | --- |
| `api_version` | `int` (`1`) | Current Extension API major version. |
| `extension_name` | `str` | Derived from filename stem (or package dir name for `__init__.py`). |
| `events` | `EventBus` | Thread-safe inter-extension pub/sub: `events.on(channel, fn) -> unsubscribe` and `events.emit(channel, payload)`. |
| `on` | `on(event, handler) -> Callable[[], None]` | Subscribes `handler(event, ctx)` in load + registration order. Returns an unsubscribe function. Unknown event names raise `ExtensionError`. |
| `register_tool` | `register_tool(tool: ToolDefinition)` | Registers a callable tool. Cannot override `"python"` or a tool owned by another extension (same extension may re-register). |
| `set_tool_exposure` | `set_tool_exposure(name, exposure)` | Changes a tool between `"codemode"`, `"direct"`, and `"hidden"`. Call it during setup: agent CLIs read the tool list once at launch (Claude Code's `--allowedTools` is fixed), so a change mid-session is not seen. |
| `get_tools` | `get_tools() -> list[ToolInfo]` | Returns sorted metadata snapshots for all registered extension tools. |
| `register_vfs` | `register_vfs(namespace, *, description, read, write=None)` | Mounts `/mnt/<namespace>/` in Small Python's `open()` and adds it to `/mnt/`. Cannot override reserved OAFS namespaces (`dev`, `env`, `cmd`, `net`, `mnt`, `tmp`, `mcp`, `skills`, `inbox`, `ext`, `scratch`) or another extension's mount. |
| `register_backend` | `register_backend(backend: ExecutionBackend)` | Registers a pluggable OAFS execution backend (`cmd`, `workspace`, `net`, `env`, `close`). Makes OAFS location-transparent so a sandbox, container, micro-VM, or remote host can execute requests while Rio keeps hooks, policy, and agent CLIs on the host. When `workspace` is set, Small Python does not mount the host `cwd`. [`rio-sandbox`](../packages/rio-sandbox/README.md) is one such backend: `/cmd` under Seatbelt or bubblewrap. |
| `register_ui` | `register_ui(ui: CliUiProvider)` | Replaces the entire human-mode CLI UI for `rio run` (`--format compact`). Receives `start(RunUiStart)` (with `run_id` and `run_dir`), live `on_event(event)`, and terminal `finish(RunUiFinish)` (including `usage`, `wall_duration_s`, `api_duration_s`, `text`, `status_bar`, and `interrupted`). Never activates in `--format json` or when `RIO_PROGRESS=0`. Fails closed if another non-replaceable UI is already registered. |
| `register_mcp_server` | `register_mcp_server(name, config)` | Programmatically registers a stdio or Streamable HTTP `McpServerConfig` (or dict). Must specify exactly one of `command` or `url`. User `~/.config/rio/mcp.json` and ACP session servers take precedence on name collisions. |
| `unregister_mcp_server` | `unregister_mcp_server(name)` | Removes an MCP server registered by the same extension. |
| `register_command` | `register_command(name, handler, *, description="")` | Registers a workflow command `handler(argv: list[str], ctx: ExtensionContext) -> int \| None`, invoked via `rio ext run <name>`. |
| `register_flag` | `register_flag(name, *, flag_type="bool", default=False, description="")` | Registers `--<name>` (`flag_type` is `"bool"` or `"str"`). Parsed on `rio run` and `rio ext run`, and forwarded into `rio mcp` via `RIO_EXT_FLAGS`. |
| `get_flag` | `get_flag(name) -> bool \| str \| None` | Returns the parsed value or declared default (`None` if unregistered). |
| `append_entry` | `append_entry(custom_type, data=None) -> EntryRecord \| None` | Persists a durable non-context record to `0600` `<run_dir>/entries.jsonl` when a context is bound. |

### Tool Exposure Modes

| Exposure | Listed in `/mnt/ext/` | Callable via `/mnt/ext/<tool>` | Listed in MCP `tools/list` | Added to Claude `--allowedTools` |
| --- | --- | --- | --- | --- |
| `"codemode"` (default) | Yes | Yes (`r+` RPC) | No (zero prompt bloat) | No |
| `"direct"` | Yes | Yes (`r+` RPC) | Yes | Yes (`mcp__rio__<name>`) |
| `"hidden"` | No | No (`FileNotFoundError`) | No | No |

`ToolDefinition` fields:

- `name: str` — identifier matching `NAME_RE`, not `"python"`.
- `description: str` — shown in `/mnt/ext/` and (when `"direct"`) MCP `tools/list`.
- `input_schema: dict[str, Any]` — JSON Schema object (default `{"type": "object", "properties": {}}`).
- `execute: Callable[[dict[str, Any], ExtensionContext], Any]` — returns native Python data (`repr()` in codemode; text or JSON string when `"direct"`).
- `exposure: Literal["codemode", "direct", "hidden"] = "codemode"`.
- `annotations: ToolAnnotations` — optional MCP hints (`read_only_hint`, `destructive_hint`, `idempotent_hint`, `open_world_hint`).

## Lifecycle Events & Dispatch Contracts

Handlers execute sequentially in extension load order, then registration order. Each event falls into one of four contracts:

1. **Fail-closed guards** (`before_run`, `before_python`, `before_cmd`, `before_mcp`): returning `block=True` **or raising any exception** raises `ExtensionBlockedError` (a `PermissionError` subclass) immediately and prevents execution. Non-blocking mutations compose: subsequent handlers receive the updated event.
2. **Composable transforms** (`after_python`, `after_mcp`, `inbox_event`): handlers run in order, each seeing prior changes. Exceptions in a transform handler are caught so completed results are not lost.
3. **Actionable boundary** (`run_end`): the first handler returning a non-empty `continue_task` schedules one follow-up bare-ADE iteration when `returncode == 0`, `cancelled == False`, and `iteration < MAX_CONTINUATIONS` (`8`).
4. **Notifications** (`run_start`, `session_start`, `session_shutdown`, `after_cmd`): return values are ignored and exceptions are isolated. `session_shutdown` is guaranteed to fire at most once per server instance.

### Event & Result Schemas

| Event Name | Event Model Fields | Result Model Fields |
| --- | --- | --- |
| `before_run` | `BeforeRunEvent`: `task: str`, `agent: str`, `model: str \| None`, `cwd: Path`, `system_prompt: str`, `env: dict[str, str]`, `iteration: int` | `BeforeRunResult`: `task`, `system_prompt`, `append_system`, `env`, `block: bool = False`, `reason: str = ""` |
| `run_start` | `RunStartEvent`: `task: str`, `agent: str`, `model: str \| None`, `cwd: Path`, `run_id: str`, `iteration: int` | `None` |
| `run_end` | `RunEndEvent`: `task: str`, `agent: str`, `model: str \| None`, `cwd: Path`, `run_id: str`, `returncode: int`, `cancelled: bool`, `iteration: int` | `RunEndResult`: `continue_task: str \| None = None` |
| `final_output` | `FinalOutputEvent`: `text: str`, `status_bar: str`, `run_id: str`, `run_dir: Path`, `agent: str`, `returncode: int`, `model: str \| None`, `snapshot_id: str \| None`, `duration_s: float`, `api_duration_s: float \| None`, `usage: RunUsage` | `FinalOutputResult`: `text: str \| None`, `status_bar: str \| None` |
| `session_start` | `SessionStartEvent`: `cwd: Path`, `run_id: str`, `out_dir: Path` | `None` |
| `session_shutdown` | `SessionShutdownEvent`: `cwd: Path`, `run_id: str` | `None` |
| `before_python` | `BeforePythonEvent`: `code: str`, `timeout_s: int`, `call_num: int` | `BeforePythonResult`: `code`, `timeout_s`, `block: bool = False`, `reason: str = ""` |
| `after_python` | `AfterPythonEvent`: `code: str`, `output: str`, `is_error: bool`, `call_num: int` | `AfterPythonResult`: `output`, `is_error` |
| `before_cmd` | `BeforeCmdEvent`: `command: str`, `timeout_s: int` | `BeforeCmdResult`: `command`, `timeout_s`, `block: bool = False`, `reason: str = ""` |
| `after_cmd` | `AfterCmdEvent`: `job_id: str`, `command: str`, `status: str`, `returncode: int \| None`, `out_path: Path` | `None` |
| `before_mcp` | `BeforeMcpEvent`: `server: str`, `tool: str`, `arguments: dict[str, Any]` | `BeforeMcpResult`: `arguments`, `block: bool = False`, `reason: str = ""` |
| `after_mcp` | `AfterMcpEvent`: `server: str`, `tool: str`, `arguments: dict[str, Any]`, `result: Any`, `is_error: bool` | `AfterMcpResult`: `result`, `replace_result: bool = False`, `is_error` |
| `inbox_event` | `InboxHookEvent`: `event_id: str`, `source: str`, `kind: str`, `sender: str`, `priority: str`, `body: str`, `data: dict[str, Any]` | `InboxHookResult`: `body`, `suppress: bool = False` |

> [!NOTE]
> In `BeforeRunResult`, `system_prompt` replaces the full system prompt; `append_system` appends a blank-line-separated section when `system_prompt` is `None`. In `AfterMcpResult`, set `replace_result=True` when replacing `result` (allowing `None` as a valid replacement value).

## `ExtensionContext` Reference

Every event handler, tool `execute()`, VFS callback, and workflow command receives `ctx: ExtensionContext`:

| Member | Type / Signature | Behavior |
| --- | --- | --- |
| `ctx.cwd` | `Path` | Resolved project working directory. |
| `ctx.run_dir` | `Path` | Current run or session directory (`~/.local/state/rio/runs/<run_id>/`). |
| `ctx.run_id` | `str` | Identifier of the current run or ACP session. |
| `ctx.mode` | `Literal["run", "mcp", "acp", "command"]` | Execution surface invoking the extension. |
| `ctx.get_flag(name)` | `bool \| str \| None` | Read a registered CLI flag value. |
| `ctx.steer(body, *, sender="extension", priority="high", data=None)` | `bool` | Push a steering event into the active `EventInbox` (returns `False` if no inbox is attached). |
| `ctx.append_entry(custom_type, data=None, *, extension="")` | `EntryRecord` | Append `{ts, custom_type, data, extension}` to `0600` `<run_dir>/entries.jsonl`. |
| `ctx.read_entries(custom_type=None)` | `list[EntryRecord]` | Read durable entries from `<run_dir>/entries.jsonl`, optionally filtered by `custom_type`. |
| `ctx.exec(command, *, timeout_s=30, cwd=None)` | `ExecResult` | Run a host command (`str` via `bash -c` or `list[str]`) in its own process group; returns `ExecResult(returncode, stdout, stderr, timed_out)`. |
| `ctx.create_snapshot(label="")` | `SnapshotRecord` | Capture a git-safe out-of-repo snapshot of `ctx.cwd`. |
| `ctx.restore_snapshot(snapshot_id, *, force=False)` | `RestoreResult` | Conflict-checked restore of a snapshot. |
| `ctx.call_tool(name, arguments=None)` | `Any` | Invoke another registered extension tool with recursion-depth protection (`MAX_NESTED_TOOL_DEPTH = 16`). |
| `ctx.run_agent(task, *, agent="claude", model=None, cwd=None, snapshot=False, append_system="")` | `AgentRunResult` | Launch a bare ADE loop as a sub-workflow step (available in `"run"` and `"command"` modes; returns `AgentRunResult(returncode, run_dir, snapshot_id)`). |

## Workflow Examples

### 1. Plan-Then-Implement Continuation + Guard

```python
from rio.extensions import (
    BeforeCmdEvent,
    BeforeCmdResult,
    BeforeRunEvent,
    BeforeRunResult,
    ExtensionAPI,
    ExtensionContext,
    RunEndEvent,
    RunEndResult,
)

EXTENSION_API_VERSION = 1


def setup(rio: ExtensionAPI) -> None:
    rio.register_flag(
        "plan-first", flag_type="bool", default=False, description="Plan before editing"
    )

    def guard_cmd(event: BeforeCmdEvent, ctx: ExtensionContext) -> BeforeCmdResult | None:
        if "rm -rf" in event.command:
            return BeforeCmdResult(block=True, reason="Destructive rm -rf is blocked")
        return None

    def before_run(event: BeforeRunEvent, ctx: ExtensionContext) -> BeforeRunResult | None:
        if ctx.get_flag("plan-first") and event.iteration == 0:
            return BeforeRunResult(append_system="Write a concise plan before editing any files.")
        return None

    def after_run(event: RunEndEvent, ctx: ExtensionContext) -> RunEndResult | None:
        if ctx.get_flag("plan-first") and event.iteration == 0 and event.returncode == 0:
            return RunEndResult(continue_task="Execute the plan and verify with tests.")
        return None

    rio.on("before_cmd", guard_cmd)
    rio.on("before_run", before_run)
    rio.on("run_end", after_run)
```

```bash
rio ext list -e ./plan_workflow.py
rio run -e ./plan_workflow.py --plan-first "Refactor auth.py"
```

### 2. Custom `/mnt/<namespace>/` VFS + Codemode Tool

```python
from typing import Any
from rio.extensions import ExtensionAPI, ExtensionContext, ToolAnnotations, ToolDefinition


def setup(rio: ExtensionAPI) -> None:
    notes: dict[str, str] = {}

    def read_notes(parts: list[str], trailing_slash: bool, ctx: ExtensionContext) -> str:
        if not parts:
            return "\n".join(sorted(notes)) + ("\n" if notes else "(empty)\n")
        return notes.get("/".join(parts), "")

    def write_notes(parts: list[str], payload: str, ctx: ExtensionContext) -> str:
        key = "/".join(parts) or "default"
        notes[key] = payload
        ctx.append_entry("note_saved", {"key": key}, extension="notes")
        return f"saved {key}\n"

    rio.register_vfs(
        "notes",
        description="scratch notes shared across python calls (/mnt/notes/<key>)",
        read=read_notes,
        write=write_notes,
    )
    rio.register_tool(
        ToolDefinition(
            name="count_notes",
            description="Return the number of saved notes",
            input_schema={"type": "object", "properties": {}},
            execute=lambda args, ctx: {"count": len(notes)},
            exposure="codemode",
            annotations=ToolAnnotations(read_only_hint=True),
        )
    )
```

### 3. Multi-Step Workflow Command (`rio ext run`)

```python
from rio.extensions import ExtensionAPI, ExtensionContext


def setup(rio: ExtensionAPI) -> None:
    def pr_pipeline(argv: list[str], ctx: ExtensionContext) -> int:
        target = " ".join(argv) or "current branch"
        snap = ctx.create_snapshot(label="before-pipeline")
        step1 = ctx.run_agent(f"Implement requested changes for {target}")
        if step1.returncode != 0:
            ctx.restore_snapshot(snap.snapshot_id)
            return step1.returncode
        step2 = ctx.run_agent("Review git diff and fix any regressions or missing tests.")
        return step2.returncode

    rio.register_command("ship", pr_pipeline, description="Snapshot, implement, and review")
```

```bash
rio ext run ship -e ./pipeline.py "Fix issue 42"
```

## Formal Guarantees

Extension trust isolation, reserved VFS namespace protection, fail-closed guards, bounded continuations, and idempotent shutdown are model-checked in `specs/extensions.py::extension_lifecycle_model` and proven in `tests/lean/RioAgent.lean`.
