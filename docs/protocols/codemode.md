# Small Python Codemode

Instead of giving the model a raw shell (`bash`), Rio exposes one MCP tool: **`python`**, backed by [Small Python](https://pypi.org/project/small-python/) (`small-python >= 0.11.0`).

## Why Codemode with Only Builtins?

Each `python` call runs in a fresh, isolated Small Python worker process configured with `std=False` and **zero custom globals**:

- **Core Python 3 + builtins only**: no `os`, `sys`, `subprocess`, `socket`, or other standard library imports, and no custom host functions in `globals()`.
- **One capability boundary (`open()`)**: `open()` accesses files in `cwd`, a fresh per-call `/tmp` scratch directory, and Rio's virtual `/rio/` namespace for progressive disclosure and MCP RPC.
- **Ephemeral scratch space**: `/tmp` is automatically removed when the call finishes, fails, or times out.
- **Model-chosen timeout**: every call chooses its own `timeout_s` (`1` to `86400`, default `120`).

## Tool Schema

By default, `rio mcp` exposes one tool in `tools/list` (`python`). Loaded extensions that register tools with `exposure="direct"` append additional entries to `tools/list`.

```json
{
  "name": "python",
  "inputSchema": {
    "type": "object",
    "properties": {
      "code": { "type": "string" },
      "timeout_s": { "type": "integer", "description": "seconds before execution is stopped" }
    },
    "required": ["code"],
    "additionalProperties": false
  }
}
```

Any unknown tool name (including `bash` or `edit`), a non-string `code`, or an out-of-range / boolean `timeout_s` returns an MCP tool error (`isError: true`) without starting a runtime. `rio mcp` also accepts `rio/steer` (JSON-RPC request returning `{"ok": true, "id": "..."}`) and `notifications/rio/steer` (JSON-RPC notification with no reply) to inject events directly into the server's inbox.

## Progressive Disclosure via `open("/rio/...")`

Instead of injecting schemas or helper globals into the prompt, the model discovers capabilities on demand by reading virtual paths under `/rio/`:

| Path | Mode | Behavior |
| --- | --- | --- |
| `/rio/` | `"r"` | Top-level index of available namespaces (`/rio/fs/`, `/rio/cmd/`, `/rio/proc/`, `/rio/net/`, `/rio/mcp/`, `/rio/skills/`, `/rio/inbox/`, `/rio/docs/`, plus `/rio/ext/` and custom `/rio/<ns>/` mounts when extensions are loaded). |
| `/rio/fs/` or `/rio/fs/<dir>` | `"r"` | Sorted directory listing inside `cwd` (trailing `/` on subdirectories; `.git` and `__pycache__` skipped; traversal outside `cwd` raises `PermissionError`). |
| `/rio/cmd/` | `"r"` | Usage notes and list of submitted asynchronous command jobs (`id`, `status`, `command`). |
| `/rio/cmd` or `/rio/cmd/new` | `"r+"` / `"w"` | Write a command string (or JSON / Python dict `{"command": ..., "timeout_s": ...}`, timeout `1..86400`, default `120`) to submit an async background request; `read()` immediately returns its job path (`/rio/cmd/0001`). |
| `/rio/cmd/<id>` | `"r"` | Summary of one job (`job`, `pid`, `proc`, `status`, `command`, `output_file`, available sub-files). |
| `/rio/cmd/<id>/status` | `"r"` | Non-blocking job state: `running`, `stopped`, `exited N (Ts)`, `killed (Ns timeout)`, or `cancelled`. |
| `/rio/cmd/<id>/output` | `"r"` | Non-blocking truncated output snapshot plus current status footer. |
| `/rio/cmd/<id>/wait` | `"r"` | Blocks until the job finishes and returns the final truncated output plus status footer. |
| `/rio/cmd/<id>/ctl` | `"w"` | Write `"kill"` or `"cancel"` to kill the process group (`SIGKILL`) and mark the job `cancelled`. |
| `/rio/proc/` | `"r"` | Plan 9 `proc(3)` index of Rio-owned session processes (`pid`, `state`, `job_id`, `command`). Never exposes foreign host processes. |
| `/rio/proc/<pid>/` | `"r"` | Lists Plan 9 per-process files (`args`, `ctl`, `cwd`, `fd`, `note`, `notepg`, `output`, `status`, `wait`). |
| `/rio/proc/<pid>/status` | `"r"` | Single-line Plan 9 status record: `<name> <user> <state> <elapsed_ms> <timeout_ms> <pgid> <job_id>` (`Running`, `Stopped`, `Exited`, `Killed`, `Cancelled`). |
| `/rio/proc/<pid>/args` | `"r"` | Command string passed to the process. |
| `/rio/proc/<pid>/cwd` | `"r"` | Resolved working directory of the process. |
| `/rio/proc/<pid>/fd` | `"r"` | Open standard descriptors (`0 r /dev/null`, `1 w <out_path>`, `2 w <out_path>`). |
| `/rio/proc/<pid>/output` | `"r"` | Non-blocking truncated combined stdout/stderr snapshot plus status footer. |
| `/rio/proc/<pid>/wait` | `"r"` | Blocks until exit and returns a Plan 9 `wait(2)` record: `<pid> <elapsed_ms> '<status>'` (`''` on exit 0, `'exit N'`, `'killed: timeout'`, or `'killed'`). |
| `/rio/proc/<pid>/ctl` | `"w"` / `"r+"` | Plan 9 process control verbs: `stop` (`SIGSTOP`), `start` (`SIGCONT`), `waitstop`, `kill`, `killgrp`, `interrupt` (`SIGINT`), `terminate` (`SIGTERM`), `hangup` (`SIGHUP`). |
| `/rio/proc/<pid>/note` | `"r"` / `"w"` / `"r+"` | Write a Plan 9 note (`interrupt`, `terminate`, `hangup`, `alarm`, `stop`, `cont`, `kill`, `usr1`, `usr2`) to `<pid>`; read recorded notes posted to `<pid>`. |
| `/rio/proc/<pid>/notepg` | `"w"` / `"r+"` | Deliver a Plan 9 note to the process's entire process group (`pgid`). |
| `/rio/net/` | `"r"` | Plan 9 `ip(3)` / `ndb(8)` networking index (`tcp/`, `udp/`, `tls/`, `cs`, `dns`, and active connections). |
| `/rio/net/cs` | `"r+"` | Connection server: write `[proto!]host!port` (`tcp`, `udp`, or `tls`) and read `/rio/net/<proto>/clone <ip>!<port>` entries. |
| `/rio/net/dns` | `"r+"` | DNS lookup: write `<hostname> [ip\|a\|aaaa]` and read `<hostname> ip <addr>` lines. |
| `/rio/net/<proto>/` | `"r"` | Lists `clone` and allocated connection directories (`0/`, `1/`, ...) for `tcp`, `udp`, or `tls`. |
| `/rio/net/<proto>/clone` | `"r"` / `"r+"` | Read to allocate a new connection id (`0`); or write an initial `ctl` command (e.g. `connect host!port` or `announce 127.0.0.1!0`) in `"r+"` mode and read the id. |
| `/rio/net/<proto>/<id>/` | `"r"` | Lists per-connection files (`ctl`, `data`, `local`, `remote`, `status`, plus `listen` for `tcp`). |
| `/rio/net/<proto>/<id>/ctl` | `"w"` / `"r+"` | Plan 9 control commands: `connect host!port`, `announce 127.0.0.1!0` (`tcp`/`udp`, loopback-only by default), `timeout <sec>` (`0.1..60`), `hangup`, `close`. |
| `/rio/net/<proto>/<id>/data` | `"r"` / `"w"` | Write UTF-8 bytes (up to 1 MiB) to send; read available bytes (up to 1 MiB; `""` on EOF). |
| `/rio/net/tcp/<id>/listen` | `"r"` | Blocks until a peer connects to an announced TCP listener and returns the accepted `<new_id>`. |
| `/rio/net/<proto>/<id>/{status,local,remote}` | `"r"` | Connection state (`Allocated`, `Announced`, `Established`, `Closed`) and Plan 9 `<ip>!<port>` endpoints. |
| `/rio/mcp/` | `"r"` | Configured external MCP server names (opens no connections). |
| `/rio/mcp/<server>/` | `"r"` | Lazily connects and lists tool names with 1-line summaries. |
| `/rio/mcp/<server>/<tool>` | `"r"` | Full description, `input_schema`, and call syntax for one tool. |
| `/rio/mcp/<server>/<tool>` | `"r+"` | Write JSON or a Python dict literal with `f.write(...)`, then `f.read()` executes the MCP call (polling `ext-tasks` automatically) and returns `repr(result)` so `eval(f.read())` yields native Python values without `import json`. |
| `/rio/skills/` | `"r"` | Lists local (`.agents/skills/`, `.claude/skills/`) and remote `ext-skills` entries. |
| `/rio/skills/<source>/<path>` | `"r"` | Reads a skill file (SHA-256 verified for remote MCP servers) or lists a skill directory. |
| `/rio/inbox/` | `"r"` | Usage notes and list of all human/peer steering messages and live MCP server notifications. |
| `/rio/inbox/unread` | `"r"` | Unacknowledged events in the inbox. |
| `/rio/inbox/peers` | `"r"` | Active sibling Rio runs (`run_id`, `pid`, `cwd`; `(self)` marks the current run). |
| `/rio/inbox/wait` | `"r"` / `"r+"` | Blocks until a new undelivered event arrives (default 30s; write integer seconds `1..300` or `{"timeout_s": N}` in `"r+"` mode). |
| `/rio/inbox/<id>` | `"r"` | Full metadata (`id`, `source`, `kind`, `sender`, `priority`, `ts`, `status`, `body`, `data`) for one event. |
| `/rio/inbox/<id>/ack` | `"w"` | Marks event `<id>` delivered and acknowledged (`/rio/inbox/ack` acknowledges all). |
| `/rio/inbox` or `/rio/inbox/send` | `"w"` / `"r+"` | Write `repr({"to": "<run_id>", "body": "...", "kind": "steer\|notify", "priority": "normal\|high\|interrupt"})` to steer a peer Rio run under the same runs root. |
| `/rio/inbox/subscribe` | `"w"` / `"r+"` | Write `repr({"server": "<name>"})` (connect & listen for notifications) or `repr({"server": "<name>", "uri": "..."})` (`resources/subscribe`). |
| `/rio/inbox/unsubscribe` | `"w"` / `"r+"` | Write `repr({"server": "<name>", "uri": "..."})` (`resources/unsubscribe`). |
| `/rio/docs/` | `"r"` | Index of bundled Rio Markdown documentation (`<path>\t<Title>`). |
| `/rio/docs/<path>` | `"r"` | Reads a documentation page (supports subdirectory listings like `/rio/docs/protocols/`, full paths like `/rio/docs/protocols/extensions.md`, and unique topic shorthands like `/rio/docs/extensions`). Strictly read-only. |
| `/rio/ext/` | `"r"` | Lists extension tools registered with `"codemode"` or `"direct"` exposure. |
| `/rio/ext/<tool>` | `"r"` / `"r+"` | Read schema & description, or write `repr(args)` in `"r+"` mode and `eval(f.read())` to execute. |
| `/rio/<namespace>/<path>` | `"r"` / `"r+"` / `"w"` | Custom virtual namespace mounted by a loaded extension via `rio.register_vfs()`. |

All `/rio/` paths except `/rio/cmd`, `/rio/cmd/new`, `/rio/cmd/<id>/ctl`, `/rio/proc/<pid>/{ctl,note,notepg}`, `/rio/net/{cs,dns,<proto>/clone,<proto>/<id>/{ctl,data}}`, `/rio/mcp/<server>/<tool>`, `/rio/inbox*` write endpoints, `/rio/ext/<tool>`, and writable custom extension VFS mounts are strictly read-only (`PermissionError` on write). Path traversal (`..` or NUL bytes) is always rejected with `PermissionError`.

## Steering & Event Inbox Protocol (v1)

Every running `rio mcp` server maintains a private `0600` append-only NDJSON file (`<run_dir>/inbox.jsonl`) and registers `<run_dir>/run.json` (`{run_id, pid, cwd, started_at}`, removed on close) so humans (`rio steer`), editors (ACP `rio/steer`), peer agents (`/rio/inbox`), and external MCP servers (`McpClient` live notifications) all feed one ordered inbox.

Each line in `inbox.jsonl` follows the v1 schema:

```json
{
  "v": 1,
  "ts": "2026-12-09T10:00:00+00:00",
  "source": "human",
  "kind": "steer",
  "sender": "human",
  "priority": "high",
  "body": "Stop editing auth.py; focus on parser.py tests.",
  "data": {}
}
```

- **Allowed enums**: `source` ∈ `{"human", "agent", "mcp", "system"}`; `kind` ∈ `{"steer", "notify", "mcp_notification"}`; `priority` ∈ `{"normal", "high", "interrupt"}`.
- **Bounds & hygiene**: `run_id` must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` (preventing path traversal); `body` is capped at 16,384 characters; stale `run.json` files from exited PIDs are ignored.
- **Exactly-once piggybacking**: undelivered events (`unread`) are appended once to the next `python` tool result right above `[exit N, Ts]` and transition to `delivered`, remaining visible in `/rio/inbox/unread` until explicitly acknowledged (`acked`) via `/rio/inbox/<id>/ack`. Model-checked in `specs/inbox_events.py`.

Command jobs submitted to `/rio/cmd` run asynchronously in their own process group on the `rio mcp` server with host secrets (`*KEY*`, `*SECRET*`, `*TOKEN*`) stripped by default (configurable in `~/.rio/config.json`). A job started in one `python` call can continue running across turns and be polled, awaited, or cancelled in later calls. When `rio mcp` closes, all remaining jobs are killed cleanly.

## Examples

```python
# Explore and edit project files using only Python 3 builtins
print(open("/rio/fs/").read())
src = open("calculator.py").read()
open("calculator.py", "w").write(src.replace("return a // b", "return a / b"))

# Submit an asynchronous command request and await its result
with open("/rio/cmd", "r+") as f:
    f.write("pytest -q")
    job = f.read().strip()
print(open(job + "/wait").read())
```

```python
# Progressive MCP discovery and call via open()
print(open("/rio/mcp/").read())  # server names only
print(open("/rio/mcp/docs/").read())  # tool names + 1-line summaries
print(open("/rio/mcp/docs/search").read())  # single tool schema

with open("/rio/mcp/docs/search", "r+") as f:
    f.write(repr({"query": "tasks"}))
    result = eval(f.read())
print(result)
```

Attempting a standard library import raises `ModuleNotFoundError` with a concise reminder:

```text
File "<codemode>", line 1
ModuleNotFoundError: No module named 'os'
Small Python provides core Python 3 language features and builtins only (no stdlib imports).
[exit 1, 0.0s]
```

## Output Formatting & Truncation

Every call streams its printed output to `~/.rio/runs/<RUN_ID>/out/NNNN.txt` (`0001.txt`, `0002.txt`, ...).

- Output up to **40,000 bytes** is returned verbatim.
- Output over **40,000 bytes** shows the first 20,000 bytes and last 20,000 bytes separated by `[N bytes omitted; full output: /path/to/0001.txt]`.
- Every call ends with a status line: `[exit N, Ts]`, `[killed after Ns timeout]`, or `[worker error, Ts]`.

The bounds of `timeout_ok` and `window` are checked by Tanny (`src/rio/tools.py`), the mount-before-exec and cleanup lifecycle in `specs/codemode_call.py`, and `/rio/` VFS write gating and lazy connection in `specs/rio_vfs.py`.
