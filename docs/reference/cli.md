# Command-line interface

```text
rio run [-a AGENT] [-m MODEL] [--cwd PATH] [--snapshot] [-e EXT]... TASK...
rio mcp [--cwd PATH] [--out PATH] [--mcp-socket PATH] [-e EXT]...
rio acp [-a AGENT] [-m MODEL] [-e EXT]...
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

`python` takes `code` and an optional `timeout_s` (1 to 86400, default 120). Code runs
in a fresh Small Python runtime (`std=False`, core Python 3 language features and
builtins only — zero custom globals) with `open()` accessing `cwd`, a per-call `/tmp`,
and virtual paths under `/rio/` (`/rio/fs/`, `/rio/cmd/`, `/rio/mcp/`, `/rio/skills/`). `rio mcp`
also advertises the `io.modelcontextprotocol/tasks` (`tasks/get`, `tasks/cancel`) and
`io.modelcontextprotocol/skills` (`skills/list`, `skills/get`, `resources/read`,
`resources/directory/read`) extensions. It returns
captured output ending in `[exit N, Ts]`, `[killed after Ns timeout]`, or
`[worker error, Ts]`. Output over 40,000 bytes shows its head and tail and the path
of the full output.

## `rio acp`

Serves [Agent Client Protocol v1](https://agentclientprotocol.com/) over
newline-delimited JSON-RPC 2.0 on stdin/stdout (`initialize`, `session/new`,
`session/prompt`, `session/cancel`, streaming `session/update`).

| Option | Description |
| --- | --- |
| `-a`, `--agent claude\|codex\|gemini\|agy` | Agent CLI used for prompts; defaults to `claude`. |
| `-m`, `--model MODEL` | Model name, passed to the agent CLI. |

`session/new` accepts `cwd` (existing absolute directory) and optional `mcpServers`
(stdio and Streamable HTTP). Diagnostics go to stderr; stdout is reserved for ACP.

## `rio ext`

Inspects loaded extensions (`~/.rio/extensions/`, `~/.rio/config.json`, `-e PATH`) or runs
an extension-registered workflow command with `ExtensionContext` (including `ctx.run_agent`).

```text
rio ext list [-e PATH]...
rio ext run COMMAND [-e PATH]... [--cwd PATH] [-a AGENT] [-m MODEL] [ARGS...]
```

See [Extensions API (v1)](../protocols/extensions.md) for the full Python API.

## `rio snapshot`

Creates, lists, and restores git-safe out-of-repo workspace snapshots stored under
`~/.rio/snapshots/`. Snapshots never modify the project's `.git/` directory and ignore
`.git/`, `.venv/`, `node_modules/`, build caches, and files over 1 MiB.

```text
rio snapshot create [--cwd PATH] [--label TEXT]
rio snapshot list [--cwd PATH]
rio snapshot restore SNAPSHOT_ID [--cwd PATH] [--force]
```

`restore` checks for post-run local edits and refuses to overwrite conflicted files unless
`--force` is passed.

## `rio steer`

Sends human or peer-agent steering messages to a running Rio agent's `0600` inbox
(`~/.rio/runs/<run_id>/inbox.jsonl`). The running agent receives the message automatically
on its next `python` tool result and can also inspect, wait on, or acknowledge it via
`/rio/inbox/`.

```text
rio steer --list
rio steer [--run RUN_ID | --cwd PATH] [--from SENDER] [--source human|agent|system] \
          [--kind steer|notify] [--priority normal|high|interrupt] MESSAGE...
```

When `--run` is omitted, Rio matches the active run whose working directory equals `--cwd`
(defaulting to the current directory).

## `rio version`

Prints the installed version.
