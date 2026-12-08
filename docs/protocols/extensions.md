# Extensions API (v1)

Rio treats coding agent CLIs (Claude Code, Codex, Gemini CLI, Antigravity) as bare LLM loops: it strips built-in tools and prompts where possible and exposes one stable, typed Python Extension API (`rio.extensions`, `API_VERSION = 1`) around the runtime so you can build custom workflows that work identically across every supported CLI and ACP editor.

## Quick Start

An extension is a Python file in `~/.rio/extensions/<name>.py` (or a package directory `~/.rio/extensions/<name>/__init__.py`) that defines `setup(rio: ExtensionAPI)`:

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
    ToolDefinition,
)

EXTENSION_API_VERSION = 1


def setup(rio: ExtensionAPI) -> None:
    rio.register_flag("plan-first", flag_type="bool", default=False, description="Plan before editing")

    def guard_cmd(event: BeforeCmdEvent, ctx: ExtensionContext) -> BeforeCmdResult | None:
        if "rm -rf" in event.command:
            return BeforeCmdResult(block=True, reason="Destructive rm -rf is blocked")
        return None

    def before_run(event: BeforeRunEvent, ctx: ExtensionContext) -> BeforeRunResult | None:
        if ctx.get_flag("plan-first") and event.iteration == 0:
            return BeforeRunResult(
                append_system="Write a short plan before editing any files."
            )
        return None

    def after_run(event: RunEndEvent, ctx: ExtensionContext) -> RunEndResult | None:
        if ctx.get_flag("plan-first") and event.iteration == 0 and event.returncode == 0:
            return RunEndResult(continue_task="Execute the plan and verify with tests.")
        return None

    rio.on("before_cmd", guard_cmd)
    rio.on("before_run", before_run)
    rio.on("run_end", after_run)
```

Load an extension explicitly during development with `-e` / `--extension`:

```bash
rio ext list -e ./plan_workflow.py
rio run -e ./plan_workflow.py --plan-first "Refactor auth.py"
```

## Discovery & Trust Boundary

Rio loads extensions in deterministic order from user-owned locations only:

1. `~/.rio/extensions/*.py` (excluding `_*.py`) and `~/.rio/extensions/<pkg>/__init__.py`
2. Paths listed under `"extensions": [...]` in `~/.rio/config.json`
3. Explicit `-e` / `--extension PATH` CLI flags (repeatable on `rio run`, `rio mcp`, `rio acp`, `rio ext`)

Repository directories such as `<cwd>/.rio/extensions/` are **never** auto-loaded.

## `ExtensionAPI` Surface

| Capability | Method | Behavior |
| --- | --- | --- |
| Lifecycle hooks | `rio.on(event, handler) -> unsubscribe` | Subscribe to typed Pydantic events in load/registration order. |
| Custom virtual filesystem | `rio.register_vfs(namespace, description=..., read=..., write=...)` | Mount `/rio/<namespace>/` inside Small Python's `open()` and list it in `/rio/`. Core namespaces (`fs`, `cmd`, `mcp`, `skills`, `inbox`, `ext`) cannot be overridden. |
| Custom tools | `rio.register_tool(ToolDefinition(...))` | Expose tools as `codemode` (under `/rio/ext/<tool>`, zero prompt bloat), `direct` (also in MCP `tools/list` and Claude `--allowedTools`), or `hidden`. Update dynamically with `rio.set_tool_exposure()`. |
| Dynamic MCP servers | `rio.register_mcp_server(name, config)` / `unregister_mcp_server(name)` | Register stdio or Streamable HTTP MCP servers programmatically (user `~/.rio/mcp.json` takes precedence on name collisions). |
| Workflow commands | `rio.register_command(name, handler, description=...)` | Run multi-step workflows via `rio ext run <name> [args...]` with `ctx.run_agent(...)`. |
| Custom CLI flags | `rio.register_flag(name, flag_type=..., default=...)` | Parsed automatically on `rio run` and `rio ext run`, and forwarded into `rio mcp`. |
| Durable session state | `rio.append_entry(custom_type, data)` / `ctx.read_entries()` | Append non-context JSONL records to `0600` `<run_dir>/entries.jsonl`. |
| Inter-extension bus | `rio.events.on(channel, fn)` / `rio.events.emit(channel, payload)` | Thread-safe pub/sub between loaded extensions. |

## Lifecycle Events & Contracts

| Event | Model -> Result | Contract |
| --- | --- | --- |
| `before_run` | `BeforeRunEvent` -> `BeforeRunResult \| None` | Fail-closed guard. Can mutate `task`, `system_prompt` / `append_system`, `env`, or `block=True`. |
| `run_start` | `RunStartEvent` -> `None` | Notification when each bare ADE iteration launches. |
| `run_end` | `RunEndEvent` -> `RunEndResult \| None` | Actionable boundary: return `continue_task="..."` for one follow-up iteration (bounded by `MAX_CONTINUATIONS = 8`). |
| `session_start` | `SessionStartEvent` -> `None` | Start long-lived resources (watchers, DBs) when `rio mcp` boots, not inside `setup()`. |
| `session_shutdown` | `SessionShutdownEvent` -> `None` | Idempotent cleanup when `rio mcp` closes. |
| `before_python` | `BeforePythonEvent` -> `BeforePythonResult \| None` | Fail-closed guard before Small Python runs; can mutate `code` / `timeout_s` or block. |
| `after_python` | `AfterPythonEvent` -> `AfterPythonResult \| None` | Composable result transform (redact secrets, append workflow hints). |
| `before_cmd` | `BeforeCmdEvent` -> `BeforeCmdResult \| None` | Fail-closed guard before `/rio/cmd` spawns a subprocess. |
| `after_cmd` | `AfterCmdEvent` -> `None` | Observe finished `/rio/cmd` jobs. |
| `before_mcp` | `BeforeMcpEvent` -> `BeforeMcpResult \| None` | Fail-closed guard before connecting/calling an external MCP tool. |
| `after_mcp` | `AfterMcpEvent` -> `AfterMcpResult \| None` | Composable external MCP tool result transform. |
| `inbox_event` | `InboxHookEvent` -> `InboxHookResult \| None` | Transform or suppress human steering, peer steering, or MCP server notifications before piggybacking. |

## `ExtensionContext`

Handlers, tools, VFS mounts, and workflow commands receive `ctx: ExtensionContext`:

- `ctx.cwd`, `ctx.run_dir`, `ctx.run_id`, `ctx.mode` (`"run"`, `"mcp"`, `"acp"`, `"command"`)
- `ctx.get_flag(name)` — read registered flag values
- `ctx.steer(body, sender=..., priority=...)` — push a steering event into the active run's inbox
- `ctx.append_entry(custom_type, data)` / `ctx.read_entries(custom_type=None)` — durable JSONL state
- `ctx.exec(command, timeout_s=30)` — run a host command safely in its own process group
- `ctx.create_snapshot(label=...)` / `ctx.restore_snapshot(snapshot_id, force=False)` — git-safe workspace checkpoints
- `ctx.run_agent(task, agent=..., model=..., cwd=..., snapshot=..., append_system=...)` — invoke a bare ADE loop as a workflow step or subagent

## Custom Virtual Filesystem Example

```python
from rio.extensions import ExtensionAPI, ExtensionContext


def setup(rio: ExtensionAPI) -> None:
    notes: dict[str, str] = {}

    def read_notes(parts: list[str], trailing_slash: bool, ctx: ExtensionContext) -> str:
        if not parts:
            return "\n".join(sorted(notes)) + ("\n" if notes else "(empty)\n")
        return notes.get("/".join(parts), "")

    def write_notes(parts: list[str], payload: str, ctx: ExtensionContext) -> str:
        key = "/".join(parts) or "default"
        notes[key] = payload
        return f"saved {key}\n"

    rio.register_vfs(
        "notes",
        description="scratch notes shared across python calls (/rio/notes/<key>)",
        read=read_notes,
        write=write_notes,
    )
```

Inside Small Python, the agent discovers `/rio/notes/` via `open("/rio/").read()` and reads or writes it using only Python's builtin `open()`.
