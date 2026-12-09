# Small Python Codemode

Instead of giving the model a raw shell (`bash`), Rio exposes one MCP tool: **`python`**, backed by [Small Python](https://pypi.org/project/small-python/) (`small-python >= 0.11.0`).

## Why Codemode with Only Builtins?

Each `python` call runs in a fresh, isolated Small Python worker process configured with `std=False` and **zero custom globals**:

- **Core Python 3 + builtins only**: no `os`, `sys`, `subprocess`, `socket`, or other standard library imports, and no custom host functions in `globals()`.
- **One capability boundary (`open()`)**: `open()` accesses files in `cwd`, a fresh per-call `/tmp` scratch directory, and Rio's virtual `/` namespace for progressive disclosure and MCP RPC.
- **Ephemeral scratch space**: `/tmp` is automatically removed when the call finishes, fails, or times out.
- **Model-chosen timeout**: every call chooses its own `timeout_s` (`1` to `86400`, default `120`). The timeout also bounds blocking reads such as `/cmd/<id>/wait`, `/proc/<pid>/wait`, `/mnt/inbox/wait`, and `/net` `listen`/`data`: when it runs out they raise `TimeoutError` and the job keeps running, so read it again in a later call. A `/mnt/mcp/<server>/<tool>` call waits for the external server until the timeout, then rio sends it `notifications/cancelled` (or `tasks/cancel` for a task) and raises `OSError`.
- **Cancellation**: MCP `notifications/cancelled` stops a running call (including one blocked in a `/` read); a cancelled `tools/call` gets no response.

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

## Progressive Disclosure via `open("/...")` (OAFS v1)

Rio implements the Plan 9-style [Open Agent File System (OAFS v1)](oafs.md) at `/`. Instead of injecting schemas or helper globals into the prompt, the model discovers capabilities on demand by reading virtual paths under `/`:

| Path | Mode | Behavior |
| --- | --- | --- |
| `/` | `"r"` | Top-level index of available Plan 9 namespaces (`/fs/`, `/dev/`, `/env/`, `/cmd/`, `/proc/`, `/net/`, `/srv/`, `/mnt/`, `/doc/`, `/tmp/`). |
| `/mnt/` | `"r"` | Index of mounted services (`/mnt/mcp/`, `/mnt/skills/`, `/mnt/inbox/`, plus `/mnt/ext/` and custom `/mnt/<ns>/` mounts when extensions are loaded). |
| `/fs/` or `/fs/<dir>` | `"r"` | Sorted directory listing inside `cwd` (trailing `/` on subdirectories; `.git` and `__pycache__` skipped; traversal outside `cwd` raises `PermissionError`). |
| `/dev/` | `"r"` | Plan 9 `cons(3)` devices: `null` (rw sink), `time`, `random`, `pid`, `user`, `sysname`, `wd`, `osversion`. All except `null` are read-only. |
| `/env/` or `/env/<NAME>` | `"r"` | Plan 9 `env(3)` read-only secret-scrubbed session environment (filtered by the same `env_policy` as `/cmd/`). |
| `/srv/` or `/srv/<key>` | `"r"` | Plan 9 `srv(3)` read-only service registry (`oafs` JSON capability manifest, `mcp/<server>`, `ext/<tool>`, `vfs/<ns>`, `peer/<run_id>`). |
| `/cmd/` | `"r"` | Usage notes and list of submitted asynchronous command jobs (`id`, `status`, `command`). |
| `/cmd` or `/cmd/new` | `"r+"` / `"w"` | Write a command string (or JSON / Python dict `{"command": ..., "timeout_s": ...}`, timeout `1..86400`, default `120`) to submit an async background request; `read()` immediately returns its job path (`/cmd/0001`). |
| `/cmd/<id>` | `"r"` | Summary of one job (`job`, `pid`, `proc`, `status`, `command`, `output_file`, available sub-files). |
| `/cmd/<id>/status` | `"r"` | Non-blocking job state: `running`, `stopped`, `exited N (Ts)`, `killed (Ns timeout)`, or `cancelled`. |
| `/cmd/<id>/output` | `"r"` | Non-blocking truncated output snapshot plus current status footer. |
| `/cmd/<id>/wait` | `"r"` | Blocks until the job finishes and returns the final truncated output plus status footer. |
| `/cmd/<id>/ctl` | `"w"` | Write `"kill"` or `"cancel"` to kill the process group (`SIGKILL`) and mark the job `cancelled`. |
| `/proc/` | `"r"` | Plan 9 `proc(3)` index of Rio-owned session processes (`pid`, `state`, `job_id`, `command`). Never exposes foreign host processes. |
| `/proc/<pid>/` | `"r"` | Lists Plan 9 per-process files (`args`, `ctl`, `cwd`, `fd`, `note`, `notepg`, `output`, `status`, `wait`). |
| `/proc/<pid>/status` | `"r"` | Single-line Plan 9 status record: `<name> <user> <state> <elapsed_ms> <timeout_ms> <pgid> <job_id>` (`Running`, `Stopped`, `Exited`, `Killed`, `Cancelled`). |
| `/proc/<pid>/args` | `"r"` | Command string passed to the process. |
| `/proc/<pid>/cwd` | `"r"` | Resolved working directory of the process. |
| `/proc/<pid>/fd` | `"r"` | Open standard descriptors (`0 r /dev/null`, `1 w <out_path>`, `2 w <out_path>`). |
| `/proc/<pid>/output` | `"r"` | Non-blocking truncated combined stdout/stderr snapshot plus status footer. |
| `/proc/<pid>/wait` | `"r"` | Blocks until exit and returns a Plan 9 `wait(2)` record: `<pid> <elapsed_ms> '<status>'` (`''` on exit 0, `'exit N'`, `'killed: timeout'`, or `'killed'`). |
| `/proc/<pid>/ctl` | `"w"` / `"r+"` | Plan 9 process control verbs: `stop` (`SIGSTOP`), `start` (`SIGCONT`), `waitstop`, `kill`, `killgrp`, `interrupt` (`SIGINT`), `terminate` (`SIGTERM`), `hangup` (`SIGHUP`). |
| `/proc/<pid>/note` | `"r"` / `"w"` / `"r+"` | Write a Plan 9 note (`interrupt`, `terminate`, `hangup`, `alarm`, `stop`, `cont`, `kill`, `usr1`, `usr2`) to `<pid>`; read recorded notes posted to `<pid>`. |
| `/proc/<pid>/notepg` | `"w"` / `"r+"` | Deliver a Plan 9 note to the process's entire process group (`pgid`). |
| `/net/` | `"r"` | Plan 9 `ip(3)` / `ndb(8)` networking index (`tcp/`, `udp/`, `tls/`, `cs`, `dns`, and active connections). |
| `/net/cs` | `"r+"` | Connection server: write `[proto!]host!port` (`tcp`, `udp`, or `tls`) and read `/net/<proto>/clone <ip>!<port>` entries. |
| `/net/dns` | `"r+"` | DNS lookup: write `<hostname> [ip\|a\|aaaa]` and read `<hostname> ip <addr>` lines. |
| `/net/<proto>/` | `"r"` | Lists `clone` and allocated connection directories (`0/`, `1/`, ...) for `tcp`, `udp`, or `tls`. |
| `/net/<proto>/clone` | `"r"` / `"r+"` | Read to allocate a new connection id (`0`); or write an initial `ctl` command (e.g. `connect host!port` or `announce 127.0.0.1!0`) in `"r+"` mode and read the id. |
| `/net/<proto>/<id>/` | `"r"` | Lists per-connection files (`ctl`, `data`, `local`, `remote`, `status`, plus `listen` for `tcp`). |
| `/net/<proto>/<id>/ctl` | `"w"` / `"r+"` | Plan 9 control commands: `connect host!port`, `announce 127.0.0.1!0` (`tcp`/`udp`, loopback-only by default), `timeout <sec>` (`0.1..60`), `hangup`, `close`. |
| `/net/<proto>/<id>/data` | `"r"` / `"w"` | Write UTF-8 bytes (up to 1 MiB) to send; read available bytes (up to 1 MiB; `""` on EOF). |
| `/net/tcp/<id>/listen` | `"r"` | Blocks until a peer connects to an announced TCP listener and returns the accepted `<new_id>`. |
| `/net/<proto>/<id>/{status,local,remote}` | `"r"` | Connection state (`Allocated`, `Announced`, `Established`, `Closed`) and Plan 9 `<ip>!<port>` endpoints. |
| `/mnt/mcp/` | `"r"` | Configured external MCP server names (opens no connections). |
| `/mnt/mcp/<server>/` | `"r"` | Lazily connects and lists tool names with 1-line summaries. |
| `/mnt/mcp/<server>/<tool>` | `"r"` | Full description, `input_schema`, and call syntax for one tool. |
| `/mnt/mcp/<server>/<tool>` | `"r+"` | Write JSON or a Python dict literal with `f.write(...)`, then `f.read()` executes the MCP call (polling `ext-tasks` automatically) and returns `repr(result)` so `eval(f.read())` yields native Python values without `import json`. |
| `/mnt/skills/` | `"r"` | Lists local (`.agents/skills/`, `.claude/skills/`) and remote `ext-skills` entries. |
| `/mnt/skills/<source>/<path>` | `"r"` | Reads a skill file (SHA-256 verified for remote MCP servers) or lists a skill directory. |
| `/mnt/inbox/` | `"r"` | Usage notes and list of all human/peer steering messages and live MCP server notifications. |
| `/mnt/inbox/unread` | `"r"` | Unacknowledged events in the inbox. |
| `/mnt/inbox/peers` | `"r"` | Active sibling Rio runs (`run_id`, `pid`, `cwd`; `(self)` marks the current run). |
| `/mnt/inbox/wait` | `"r"` / `"r+"` | Blocks until a new undelivered event arrives (default 30s; write integer seconds `1..300` or `{"timeout_s": N}` in `"r+"` mode). |
| `/mnt/inbox/<id>` | `"r"` | Full metadata (`id`, `source`, `kind`, `sender`, `priority`, `ts`, `status`, `body`, `data`) for one event. |
| `/mnt/inbox/<id>/ack` | `"w"` | Marks event `<id>` delivered and acknowledged (`/mnt/inbox/ack` acknowledges all). |
| `/mnt/inbox` or `/mnt/inbox/send` | `"w"` / `"r+"` | Write `repr({"to": "<run_id>", "body": "...", "kind": "steer\|notify", "priority": "normal\|high\|interrupt"})` to steer a peer Rio run under the same runs root. |
| `/mnt/inbox/subscribe` | `"w"` / `"r+"` | Write `repr({"server": "<name>"})` (connect & listen for notifications) or `repr({"server": "<name>", "uri": "..."})` (`resources/subscribe`). |
| `/mnt/inbox/unsubscribe` | `"w"` / `"r+"` | Write `repr({"server": "<name>", "uri": "..."})` (`resources/unsubscribe`). |
| `/doc/` | `"r"` | Index of bundled Rio Markdown documentation (`<path>\t<Title>`). |
| `/doc/<path>` | `"r"` | Reads a documentation page (supports full paths like `/doc/extensions.md` and topic shorthands like `/doc/extensions` or `/doc/oafs`). Strictly read-only. |
| `/mnt/ext/` | `"r"` | Lists extension tools registered with `"codemode"` or `"direct"` exposure. |
| `/mnt/ext/<tool>` | `"r"` / `"r+"` | Read schema & description, or write `repr(args)` in `"r+"` mode and `eval(f.read())` to execute. |
| `/mnt/<namespace>/<path>` | `"r"` / `"r+"` / `"w"` | Custom virtual namespace mounted by a loaded extension via `rio.register_vfs()`. |

All `/` paths except `/dev/null`, `/cmd`, `/cmd/new`, `/cmd/<id>/ctl`, `/proc/<pid>/{ctl,note,notepg}`, `/net/{cs,dns,<proto>/clone,<proto>/<id>/{ctl,data}}`, `/mnt/mcp/<server>/<tool>`, `/mnt/inbox*` write endpoints, `/mnt/ext/<tool>`, and writable custom extension VFS mounts are strictly read-only (`PermissionError` on write). Path traversal (`..` or NUL bytes) is always rejected with `PermissionError`.

## Steering & Event Inbox Protocol (v1)

Every running `rio mcp` server reads a private Maildir (`<run_dir>/inbox/{tmp,new,cur}`, dirs `0700`, files `0600`) and registers `<run_dir>/run.json` (`{run_id, pid, cwd, started_at}`, removed on close) so humans (`rio steer`), editors (ACP `rio/steer`), peer agents (`/mnt/inbox`), and external MCP servers (`McpClient` live notifications) all feed one ordered inbox.

Each message file holds one JSON object in the v1 schema:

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
- **Bounds & hygiene**: `run_id` must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` (preventing path traversal); `body` is capped at 16,384 characters and the whole message at 128 KiB (larger messages are rejected); stale `run.json` files from exited PIDs are ignored.
- **Exactly-once piggybacking**: undelivered events (`unread`) are appended once to the next `python` tool result right above `[exit N, Ts]` and transition to `delivered` (moved to `cur/`), remaining visible in `/mnt/inbox/unread` until explicitly acknowledged (`acked`) via `/mnt/inbox/<id>/ack`. Model-checked in `specs/inbox_events.py`.

Command jobs submitted to `/cmd` run asynchronously in their own process group on the `rio mcp` server with host secrets (`*KEY*`, `*SECRET*`, `*TOKEN*`) stripped by default (configurable in `~/.rio/config.json`). A job started in one `python` call can continue running across turns and be polled, awaited, or cancelled in later calls. When `rio mcp` closes, all remaining jobs are killed cleanly.

## Examples

```python
# Explore and edit project files using only Python 3 builtins
print(open("/fs/").read())
src = open("calculator.py").read()
open("calculator.py", "w").write(src.replace("return a // b", "return a / b"))

# Submit an asynchronous command request and await its result
with open("/cmd", "r+") as f:
    f.write("pytest -q")
    job = f.read().strip()
print(open(job + "/wait").read())
```

```python
# Progressive MCP discovery and call via open()
print(open("/mnt/mcp/").read())  # server names only
print(open("/mnt/mcp/docs/").read())  # tool names + 1-line summaries
print(open("/mnt/mcp/docs/search").read())  # single tool schema

with open("/mnt/mcp/docs/search", "r+") as f:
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
- Every call ends with a status line: `[exit N, Ts]`, `[killed after Ns timeout]`, `[cancelled, Ts]`, or `[worker error, Ts]`.

The bounds of `timeout_ok` and `window` are checked by Tanny (`src/rio/tools.py`), the mount-before-exec cleanup, deadline-bounded blocking reads, and cancellation lifecycle in `specs/codemode_call.py`, and `/` VFS write gating and lazy connection in `specs/rio_vfs.py`.
