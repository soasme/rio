# Python SDK

Rio exposes a stable, typed top-level Python library API (`rio.API_VERSION == 1`, PEP 561 `py.typed`) built on standard-library dataclasses with zero Pydantic runtime dependencies.

## Stable Top-Level API (`import rio`)

| Symbol | Purpose |
| --- | --- |
| `rio.run(...) -> RunResult` | Run Claude Code, Codex, Gemini CLI, or Antigravity headless with Small Python codemode over MCP, optional snapshots, extensions, cancellation, and `compact` or streaming `json` events. |
| `rio.Session(...)` | Context-managed persistent Small Python + [OAFS v1](oafs.md) session with `.exec()`, `.steer()`, `.create_snapshot()`, and `.restore_snapshot()`. |
| `rio.exec_code(...) -> CodeResult` | One-shot Small Python execution with OAFS v1 mounted at `/`. |
| `rio.RunResult`, `rio.CodeResult` | Structured dataclass results with `.ok` and `.to_dict()`. |
| `rio.steer()`, `rio.list_runs()` | Inspect and steer active Rio runs. |
| `rio.list_sessions()`, `rio.resolve_session()`, `rio.load_session_history()`, `rio.SessionRecord`, `rio.SessionHistory` | Inspect recorded session metadata, full event history, and extension entries. |
| `rio.render_prompt()`, `rio.list_prompts()`, `rio.PromptTemplate` | Load and expand user-owned `~/.config/rio/prompts/*.md` templates. |
| `rio.InMemoryTelemetry`, `rio.TelemetryContext`, `rio.NOOP_TELEMETRY` | Zero-dependency passive callback-scoped telemetry spans for `rio.run()` and `rio.Session`. |
| `rio.ExecutionBackend`, `rio.CmdBackend`, `rio.WorkspaceBackend`, `rio.NetBackend` | Pluggable OAFS execution backends registered via `ExtensionAPI.register_backend()`. |
| `rio.CliUi`, `rio.CliUiProvider`, `rio.RunUiStart`, `rio.RunUiFinish` | Pluggable CLI UI contracts registered via `ExtensionAPI.register_ui()`. |
| `rio.SnapshotStore`, `rio.ExtensionRuntime`, `rio.ExtensionAPI`, `rio.ToolDefinition`, `rio.McpServerConfig`, `rio.NetPolicy` | Re-exported stable types for snapshots, extensions, external MCP servers, and network policy. |

## Running an Agent CLI Programmatically

`rio.run()` defaults to `capture_output=True` so stdout, stderr, and parsed JSON events are returned in `RunResult`. Pass `output_format="json"` to request streaming NDJSON from the agent CLI and optionally handle events live with `on_event`:

```python
import rio

result = rio.run(
    "Summarize README.md in one sentence.",
    agent="claude",
    model="sonnet",
    cwd=".",
    output_format="json",
    on_event=lambda event: print(event.get("type")),
)
print(result.ok, result.returncode, result.run_dir)
print(len(result.events), "events")
```

See [examples/sdk/03_headless_run.py](../examples/sdk/03_headless_run.py).

Pass `resume=` an earlier run's ID (or unique prefix) to send the task as that run's next message. The run keeps its run dir, agent, and cwd; `model` and `thinking` may change:

```python
first = rio.run("Add a parser for config files.", cwd=".")
rio.run("Now add tests for it.", resume=first.run_id)
```

Pass `verify=` a shell command that must pass before the run counts as done. Failed output goes back to the agent, up to three times:

```python
rio.run("Fix the failing parser tests.", verify="uv run pytest -q tests/test_parser.py")
```

## Minimal Codemode Execution

```python
import rio

result = rio.exec_code(
    'print(open("/").read())\nprint(open("/dev/osversion").read().strip())\n',
    cwd=".",
    timeout_s=10,
)
print(result.ok, result.returncode)
print(result.output)
```

See [examples/sdk/01_minimal.py](../examples/sdk/01_minimal.py).

## Persistent Session with Custom VFS & Extensions

`rio.Session` shares one `CmdManager`, `NetManager`, `McpClient`, `EventInbox`, and `ExtensionRuntime` across multiple `.exec()` calls and releases all resources when the context exits:

```python
import rio

rt = rio.ExtensionRuntime()
state = {"status": "ready"}


def setup(api: rio.ExtensionAPI) -> None:
    api.register_vfs(
        "state",
        description="in-memory workflow state (/mnt/state/)",
        read=lambda rest, _slash, _ctx: state["status"] + "\n",
        write=lambda rest, body, _ctx: state.__setitem__("status", body.strip()) or "ok\n",
    )
    api.register_tool(
        rio.ToolDefinition(
            name="word_count",
            description="Count words in text",
            input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
            execute=lambda args, _ctx: {"words": len(str(args.get("text", "")).split())},
        )
    )


rt.load_setup("custom", setup)

with rio.Session(cwd=".", extensions=rt) as session:
    res = session.exec(
        'with open("/mnt/state/now", "w") as f:\n'
        '    f.write("running")\n'
        'print(open("/mnt/state/now").read().strip())\n'
        'with open("/mnt/ext/word_count", "r+") as f:\n'
        '    f.write(repr({"text": "plan 9 agent fs"}))\n'
        "    print(eval(f.read()))\n",
        timeout_s=10,
    )
    print(res.output)
```

See [examples/sdk/02_custom_vfs_and_hooks.py](../examples/sdk/02_custom_vfs_and_hooks.py).

## Lower-Level Modules

All core submodules remain directly importable for custom wiring:

| Module | Purpose |
| --- | --- |
| `rio.api` | High-level library implementation (`run`, `Session`, `exec_code`, `RunResult`, `parse_json_line`) |
| `rio.tools` | `exec_code()`, `run_code()`, `call()`, `CodeResult` — Small Python (`std=False`) with OAFS v1 |
| `rio.vfs` | `RioVfs` — host backing store for `/` (`/dev/`, `/env/`, `/cmd/`, `/net/`, `/mnt/`) |
| `rio.cmd` | `CmdManager` — Inferno `cmd(3)` device behind `/cmd/` |
| `rio.net` | `NetManager`, `NetPolicy` — Plan 9 `/net/` (`tcp`, `udp`, `cs`, `dns`) |
| `rio.mcp_client` | `McpClient`, `McpServerConfig` — lazy stdio & Streamable HTTP MCP client |
| `rio.inbox` | `EventInbox` — ordered steering and live MCP notification queue behind `/mnt/inbox` |
| `rio.extensions` | `ExtensionRuntime`, `ExtensionContext`, `ToolDefinition` — Extension API (v1) |
| `rio.snapshots` | `SnapshotStore` — git-safe out-of-repo workspace snapshots with conflict-checked rollback |
| `rio.agents` | `Run`, `Launch`, `AGENTS`, `resolve_launch` — agent CLI command builders |

## Embedding an MCP or ACP Server

- **MCP stdio server**: instantiate `rio.mcp.Server(cwd, out_dir, extensions=rt)` and pass JSON-RPC messages to `server.handle(msg)` (or `rio.mcp.serve(server)` for stdio).
- **ACP v1 server**: instantiate `rio.acp.Server(write, agent="claude", extensions=[...])` or call `rio.acp.serve(...)`.
- **Runtime dependencies**: Rio wheels require only `small-python` and `cryptography`.
