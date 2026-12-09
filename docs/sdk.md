# Python SDK

Rio's runtime is composed of small, zero-Pydantic standard-library dataclass modules so you can embed Small Python codemode, the Plan 9 [Open Agent File System (OAFS v1)](oafs.md), MCP clients, extensions, or headless CLI launches directly in your own Python applications.

## Core Modules

| Module | Purpose |
| --- | --- |
| `rio.tools` | `run_code()` and `call()` — execute Small Python (`std=False`) with OAFS v1 mounted at `/` |
| `rio.vfs` | `RioVfs` — host backing store for `/`, `/fs/`, `/dev/`, `/env/`, `/cmd/`, `/proc/`, `/net/`, `/srv/`, `/mnt/`, `/doc/` |
| `rio.cmd` | `CmdManager` — async `/cmd/<id>` jobs and Plan 9 `/proc/<pid>/` process control |
| `rio.net` | `NetManager`, `NetPolicy` — Plan 9 `/net/` (`tcp`, `udp`, `tls`, `cs`, `dns`) |
| `rio.mcp_client` | `McpClient`, `McpServerConfig` — lazy stdio & Streamable HTTP MCP client with OAuth, Tasks, Skills, and live notifications |
| `rio.inbox` | `EventInbox` — ordered steering and live MCP notification queue behind `/mnt/inbox/` |
| `rio.extensions` | `ExtensionRuntime`, `ExtensionContext`, `ToolDefinition` — Extension API (v1) |
| `rio.snapshots` | `SnapshotStore` — git-safe out-of-repo workspace snapshots with conflict-checked rollback |
| `rio.agents` | `Run`, `AGENTS`, `resolve_launch` — launch Claude Code, Codex, Gemini CLI, or Antigravity headless |

## Minimal Codemode Execution

```python
from pathlib import Path
from rio import tools

cwd = Path(".").resolve()
output_file = Path("/tmp/call-0001.txt")

result = tools.run_code(
    'print(open("/").read())\nprint(open("/dev/osversion").read().strip())\n',
    timeout=10,
    cwd=cwd,
    out=output_file,
)
print(result)
```

See [examples/sdk/01_minimal.py](../examples/sdk/01_minimal.py).

## Persistent Session with Custom VFS & Extensions

Share one `CmdManager`, `NetManager`, `McpClient`, `EventInbox`, and `ExtensionRuntime` across multiple turns so background `/cmd/` jobs, `/proc/` processes, `/net/` connections, and extension state persist between calls:

```python
from pathlib import Path
from rio import tools
from rio.cmd import CmdManager
from rio.extensions import ExtensionAPI, ExtensionContext, ExtensionRuntime, ToolDefinition
from rio.inbox import EventInbox
from rio.mcp_client import McpClient
from rio.net import NetManager
from rio.vfs import RioVfs

cwd = Path(".").resolve()
run_dir = cwd / ".tmp-run"

rt = ExtensionRuntime()
state = {"status": "ready"}


def setup(rio: ExtensionAPI) -> None:
    rio.register_vfs(
        "state",
        description="in-memory workflow state (/mnt/state/)",
        read=lambda rest, _slash, _ctx: state["status"] + "\n",
        write=lambda rest, body, _ctx: state.__setitem__("status", body.strip()) or "ok\n",
    )
    rio.register_tool(
        ToolDefinition(
            name="word_count",
            description="Count words in text",
            input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
            execute=lambda args, _ctx: {"words": len(str(args.get("text", "")).split())},
        )
    )


rt.load_setup("custom", setup)
ctx = ExtensionContext(cwd=cwd, run_dir=run_dir, run_id=run_dir.name, mode="mcp", runtime=rt)

client = McpClient({})
cmds = CmdManager(cwd, run_dir / "out", extensions=rt, ext_ctx=ctx)
nets = NetManager()
inbox = EventInbox(run_dir, cwd, register=False)
vfs = RioVfs(cwd, client, cmds, inbox=inbox, extensions=rt, ext_ctx=ctx, net_manager=nets)

try:
    out = tools.run_code(
        'with open("/mnt/state/now", "w") as f:\n'
        '    f.write("running")\n'
        'print(open("/mnt/state/now").read().strip())\n'
        'with open("/mnt/ext/word_count", "r+") as f:\n'
        '    f.write(repr({"text": "plan 9 agent fs"}))\n'
        "    print(eval(f.read()))\n",
        timeout=10,
        cwd=cwd,
        out=run_dir / "out" / "0001.txt",
        vfs=vfs,
    )
    print(out)
finally:
    nets.close()
    cmds.close()
    client.close()
    inbox.close()
```

See [examples/sdk/02_custom_vfs_and_hooks.py](../examples/sdk/02_custom_vfs_and_hooks.py).

## Embedding an MCP or ACP Server

- **MCP stdio server**: instantiate `rio.mcp.Server(cwd, out_dir, extensions=rt)` and pass JSON-RPC messages to `server.handle(msg)` (or `server.serve()` for stdio).
- **ACP v1 server**: instantiate `rio.acp.AcpServer(default_agent="claude", extension_paths=[...])` and call `server.serve()`.
- **Runtime dependencies**: Rio wheels require only `small-python` and `cryptography` (no Pydantic or `temporal-typing` required at runtime).
