# Command-line interface

```text
rio run [-a AGENT] [-m MODEL] [-t LEVEL] [--cwd PATH] [--snapshot] [-e EXT]... TASK...
rio mcp [--cwd PATH] [--out PATH] [--mcp-socket PATH] [-e EXT]...
rio 9p [--cwd PATH] [--socket PATH]
rio acp [-a AGENT] [-m MODEL] [-t LEVEL] [-e EXT]...
rio ext {list,run} ...
rio snapshot {create,list,restore} ...
rio steer [--list | --run RUN_ID | --cwd PATH] MESSAGE...
rio version
```

A subcommand is required. Bare `rio` prints usage to stderr and exits with status 2.

## `rio run`

Runs a task with an agent CLI in headless mode and Rio's Small Python `python`
codemode tool over MCP. A sole Markdown file is read as task text; otherwise the
arguments are joined.

| Option | Description |
| --- | --- |
| `-a`, `--agent claude\|codex\|gemini\|agy` | Agent CLI; defaults to `claude`. It must be installed and logged in. |
| `-m`, `--model MODEL` | Model name, passed to the agent CLI. |
| `-t`, `--thinking low\|medium\|high\|xhigh\|max` | Reasoning effort level (`--effort` on `claude`/`agy`; `-c model_reasoning_effort=...` on `codex`). |
| `--cwd PATH` | Project directory; defaults to the current directory. |
| `--snapshot` | Capture a git-safe out-of-repo workspace snapshot before running (also enabled via `"snapshots": true` in `~/.rio/config.json`). |
| `-e`, `--extension PATH` | Load a Rio extension file or package directory (repeatable; custom extension flags registered via `rio.register_flag()` are accepted directly on `rio run`). |

The agent CLI writes to the terminal directly. Rio then prints `Run: DIR` on
stderr and exits with the CLI's exit code; 1 if `--cwd` does not exist or the CLI
cannot be launched, 130 on interrupt.

`rio run` reports its status to the terminal with
[OSC 7501](https://mitchellh.com/writing/program-status-osc7501) on stderr:
`working` while it runs, then `done`, `error`, or `idle` on interrupt. It reports
when stderr is a terminal and `TERM` is not `dumb`. Set `RIO_PROGRAM_STATUS=1` or
`RIO_PROGRAM_STATUS=0` to force reporting on or off.

## `rio mcp`

Serves the `python` codemode tool over stdio MCP until stdin closes.

| Option | Description |
| --- | --- |
| `--cwd PATH` | Working directory mounted for `open()`; defaults to the current directory. |
| `--out PATH` | Directory for full call output; defaults to a new `~/.rio/runs/RUN_ID/out`. |
| `--mcp-socket PATH` | Optional `0600` Unix domain socket serving per-session MCP servers and relaying ACP tool updates (authenticated with `RIO_MCP_SOCKET_TOKEN`). |
| `-e`, `--extension PATH` | Load a Rio extension file or package directory (repeatable). |

`python` takes `code` and an optional `timeout_s` (1 to 86400, default 120). Code runs
in a fresh Small Python runtime (`std=False`, core Python 3 language features and
builtins only — zero custom globals) with `open()` accessing `cwd`, a per-call `/tmp`,
and virtual paths under `/` (`/fs/`, `/cmd/`, `/mnt/mcp/`, `/mnt/skills/`,
`/mnt/inbox/`, `/doc/`, `/mnt/ext/`, and extension VFS mounts). `rio mcp` also advertises the
`io.modelcontextprotocol/skills` (`skills/list`, `skills/get`, `resources/list`,
`resources/read`, `resources/directory/read`) extension, plus the `rio/steer`
request. It returns captured output ending in `[exit N, Ts]`,
`[killed after Ns timeout]`, or `[worker error, Ts]`. Output over 40,000 bytes shows
its head and tail and the path of the full output.

## `rio 9p`

Serves the OAFS tree over 9P2000 on a Unix domain socket until SIGTERM, SIGHUP, or
Ctrl-C, then kills remaining `/cmd` jobs. Prints the socket path on stdout.
See [Serving OAFS over 9P](oafs.md#serving-oafs-over-9p).

| Option | Description |
| --- | --- |
| `--cwd PATH` | Working directory served at `/fs/`; defaults to the current directory. |
| `--socket PATH` | Socket path; defaults to `~/.rio/runs/RUN_ID/9p.sock`. A missing directory is created `0700`; an existing one must be `0700` or Rio refuses to start. The socket is `0600`. |

## `rio acp`

Serves [Agent Client Protocol v1](https://agentclientprotocol.com/) over
newline-delimited JSON-RPC 2.0 on stdin/stdout (`initialize`, `session/new`,
`session/prompt`, `session/cancel`, `_rio/steer`, streaming
`session/update` with `tool_call`, `tool_call_update`, and `agent_message_chunk`).

| Option | Description |
| --- | --- |
| `-a`, `--agent claude\|codex\|gemini\|agy` | Default agent CLI for new ACP sessions; switchable live via `session/set_config_option` / `session/set_mode`. |
| `-m`, `--model MODEL` | Default model name for new ACP sessions. |
| `-t`, `--thinking low\|medium\|high\|xhigh\|max` | Default reasoning effort level for new ACP sessions. |
| `-e`, `--extension PATH` | Load a Rio extension file or package directory (repeatable). |

`session/new` accepts `cwd` (existing absolute directory) and optional `mcpServers`
(stdio and Streamable HTTP). Diagnostics go to stderr; stdout is reserved for ACP.

## `rio ext`

Inspects loaded extensions (`~/.rio/extensions/`, `~/.rio/config.json`, `-e PATH`) or runs
an extension-registered workflow command with `ExtensionContext` (including `ctx.run_agent`).

```text
rio ext list [-e PATH]...
rio ext run COMMAND [-e PATH]... [--cwd PATH] [-a AGENT] [-m MODEL] [ARGS...]
```

See [Extensions API (v1)](extensions.md) for the full Python API.

## `rio snapshot`

Creates, lists, and restores git-safe out-of-repo workspace snapshots stored under
`~/.rio/snapshots/`. Snapshots never modify the project's `.git/` directory, skip files
ignored by the workspace's `.gitignore` files, dependency and cache dirs such as `.venv/` and
`node_modules/`, symlinks, and files over 1 MiB, and keep the
newest 50 snapshots per workspace.

```text
rio snapshot create [--cwd PATH] [--label TEXT]
rio snapshot list [--cwd PATH]
rio snapshot restore SNAPSHOT_ID [--cwd PATH] [--force]
```

`restore` checks for post-run local edits and refuses to overwrite conflicted files unless
`--force` is passed.

## `rio steer`

Sends human or peer-agent steering messages to a running Rio agent's inbox
(the `~/.rio/runs/<run_id>/inbox/` Maildir). The running agent receives the message automatically
on its next `python` tool result and can also inspect, wait on, or acknowledge it via
`/mnt/inbox/`.

```text
rio steer --list
rio steer [--run RUN_ID | --cwd PATH] [--from SENDER] [--source human|agent|system] \
          [--kind steer|notify] [--priority normal|high|interrupt] MESSAGE...
```

When `--run` is omitted, Rio matches the active run whose working directory equals `--cwd`
(defaulting to the current directory). A message for a run that is not running (for
example an ACP session between turns) is queued in its Maildir and delivered on its next
turn; `rio steer` says so instead of `Steered`.

| Option | Description |
| --- | --- |
| `--list` | List active Rio runs (`run_id`, `pid`, `cwd`, `started_at`). |
| `--run RUN_ID` | Target a specific run ID under `~/.rio/runs/`. |
| `--cwd PATH` | Match the most recent active run in `PATH` (default: current directory). |
| `--from SENDER` | Sender label (default: `human`). |
| `--source human\|agent\|system` | Event source (default: `human`). |
| `--kind steer\|notify` | Event kind (default: `steer`). |
| `--priority normal\|high\|interrupt` | Event priority (default: `high`). |

## Environment Variables

| Variable | Surface | Purpose |
| --- | --- | --- |
| `RIO_PROGRAM_STATUS` | `rio run` | Set `1` or `0` to force OSC 7501 status reporting on or off. |
| `RIO_MCP_SOCKET_TOKEN` | `rio acp` -> `rio mcp` | Per-session bearer token for `--mcp-socket` (stripped from `/cmd/` by default). |
| `RIO_EXT_FLAGS` | `rio run` -> `rio mcp` | JSON object forwarding parsed extension CLI flag values into `rio mcp`. |

## `rio version`

Prints the installed version.
