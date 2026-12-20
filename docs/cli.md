# Command-line interface

```text
rio run [-a AGENT] [-r RUN] [--verify CMD] [-m MODEL] [-t LEVEL] [--cwd PATH] [--snapshot] [--format compact|json] [--mcp-config PATH]... [-e EXT]... TASK...
rio mcp [--cwd PATH] [--out PATH] [--mcp-socket PATH] [--mcp-config PATH]... [-e EXT]...
rio acp [-a AGENT] [-m MODEL] [-t LEVEL] [--mcp-config PATH]... [-e EXT]...
rio ext {list,run} ...
rio snapshot {create,list,restore} ...
rio steer [--list | --cwd PATH] [--format compact|json] [SESSION_ID] MESSAGE...
rio session [SESSION_ID] [--list] [--limit N] [--format compact|json]
rio version [--format compact|json]
```

A subcommand is required. Bare `rio` prints usage to stderr and exits with status 2.

## `rio run`

Runs a task with an agent CLI in headless mode and Rio's Small Python `python`
codemode tool over MCP. A sole Markdown file is read as task text; a leading
`@NAME` expands user-owned `~/.config/rio/prompts/NAME.md` with positional
arguments (`$1..$N`, `$@`, `$ARGUMENTS`, `${N:-default}`); otherwise the
arguments are joined.

| Option | Description |
| --- | --- |
| `-a`, `--agent claude\|codex\|gemini\|agy` | Agent CLI; defaults to `claude`. It must be installed and logged in. |
| `-r`, `--resume RUN` | Send TASK as the next message of an earlier run (run ID or unique prefix). The run keeps its run directory, agent, and working directory; `--model` and `--thinking` apply to this message. Works for `claude` and `codex` runs that are not running. |
| `--verify CMD` | Completion gate. After the agent CLI exits 0, Rio runs `CMD` with `/bin/sh` in the project (30-minute limit; full output in `out/verify-N.txt`). If it fails, Rio sends the exit code and the last 4,000 characters of output back as the next message of the same session (`claude`, or `codex` with a reported thread; other agents get the task again with the failure), up to 3 times. A check still failing after that ends the run with exit code 1. With `--format json`, each check emits `{"type":"rio.verify","command":...,"returncode":N,"fix":N}`. |
| `-m`, `--model MODEL` | Model name, passed to the agent CLI. |
| `-t`, `--thinking low\|medium\|high\|xhigh\|max` | Reasoning effort level (`--effort` on `claude`/`agy`; `-c model_reasoning_effort=...` on `codex`). |
| `--cwd PATH` | Project directory; defaults to the current directory. |
| `--snapshot` | Capture a git-safe out-of-repo workspace snapshot before running (also enabled via `"snapshots": true` in `~/.config/rio/config.json`). |
| `--format compact\|json` | Output format; defaults to `compact`. With `json`, Rio enables the agent CLI's streaming JSON/NDJSON flag, forwards every JSON event line on stdout (wrapping stray plain text as `{"type":"rio.stdout","text":...}`), and appends a final `{"type":"rio.run",...}` summary line (or `{"type":"rio.error",...}` on launch error) instead of printing `Run: DIR` on stderr. |
| `--mcp-config PATH` | Load this MCP server config JSON file instead of `<cwd>/.mcp.json`, which is loaded by default (repeatable). Fails closed on missing files or name collisions with `~/.config/rio/mcp.json`. |
| `-e`, `--extension PATH` | Load a Rio extension file or package directory (repeatable; custom extension flags registered via `rio.register_flag()` are accepted directly on `rio run`). |

In default human mode (`--format compact` when stderr is a terminal and `TERM` is
not `dumb`), `rio run` renders a live **status bar** fixed on top (header) above an
ephemeral thinking/progress block on stderr. The status bar updates in realtime with
the session link, token count, cost, and API/wall duration (default:
`{session} | {tokens} | {cost} | {duration}`, where `{session}` is an OSC 8 link to
the run directory, `{cost}` formats exact `$0.xxxx` or model-estimated `~$0.xxxx` up
to 4 decimal places, and `{duration}` shows `api Xs / wall Ys` when API latency is
reported or `wall Ys` otherwise). On completion, the ephemeral thinking block is
erased, leaving the finalized status bar on top and only the final assistant text
below on stdout (no footer). Customize the status bar via `"status_bar"` in
`~/.config/rio/config.json`, the `RIO_STATUS_BAR` environment variable (set `""` to
hide), or an extension's `final_output` hook. To replace the entire human-mode CLI
UI, register a `CliUiProvider` in an extension via `rio.register_ui()`. Supported
status bar placeholders: `{session}`, `{run_id}`, `{run_dir}`, `{session_id}`,
`{tokens}`, `{input_tokens}`, `{output_tokens}`, `{total_tokens}`, `{cost}`,
`{agent}`, `{model}`, `{duration}`, `{api_duration}`, `{wall_duration}`,
`{returncode}`, `{snapshot_id}`, `{status}`. Set `RIO_PROGRESS=1` or `RIO_PROGRESS=0`
to force the status bar/progress block or custom UI on or off. When stderr is not a
terminal (or `RIO_PROGRESS=0`) and no custom UI extension is active, the agent CLI
writes directly and Rio prints `Run: DIR` on stderr. Rio exits with the CLI's exit
code; 1 if `--cwd` does not exist, the CLI cannot be launched, or the `--verify` command still fails, 124 when the
[watchdog](settings.md#watchdog-configjson) stops a CLI that made no progress, 130 on interrupt.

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
| `--out PATH` | Directory for full call output; defaults to a new `~/.local/state/rio/runs/RUN_ID/out`. |
| `--mcp-socket PATH` | Optional `0600` Unix domain socket serving per-session MCP servers and relaying ACP tool updates (authenticated with `RIO_MCP_SOCKET_TOKEN`). |
| `--mcp-config PATH` | Load an explicit MCP server config JSON file (repeatable). |
| `-e`, `--extension PATH` | Load a Rio extension file or package directory (repeatable). |

`python` takes `code` and an optional `timeout_s` (1 to 86400, default 120). Code runs
in a fresh Small Python runtime (`std=False`, core Python 3 language features and
builtins plus small `json`, `os`, `os.path`, and `sys` modules — zero custom globals) with `open()` accessing `cwd`, a per-call `/tmp`,
and the [OAFS](oafs.md) tree under `/` (`/dev/`, `/env/`, `/cmd/`, `/net/`, `/mnt/`). `rio mcp` also advertises the
`io.modelcontextprotocol/skills` (`skills/list`, `skills/get`, `resources/list`,
`resources/read`, `resources/directory/read`) extension, plus the `rio/steer`
request. It returns captured output ending in `[exit N, Ts]`,
`[killed after Ns timeout]`, or `[worker error, Ts]`. Output over 40,000 bytes shows
its head and tail and the path of the full output.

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
| `--mcp-config PATH` | Load an explicit MCP server config JSON file for all ACP sessions (repeatable). |
| `-e`, `--extension PATH` | Load a Rio extension file or package directory (repeatable). |

`session/new` accepts `cwd` (existing absolute directory) and optional `mcpServers`
(stdio and Streamable HTTP). Diagnostics go to stderr; stdout is reserved for ACP.

## `rio ext`

Inspects loaded extensions (`~/.config/rio/extensions/`, `~/.config/rio/config.json`, `-e PATH`), runs
an extension-registered workflow command with `ExtensionContext` (including `ctx.run_agent`), or turns an
extension on or off in `config.json`. `enable` loads the extension first and saves nothing if it fails;
a path is saved as an absolute path, anything else as an installed module name.

```text
rio ext list [--format compact|json] [-e PATH]...
rio ext run COMMAND [-e PATH]... [--cwd PATH] [-a AGENT] [-m MODEL] [-t LEVEL] [--verify CMD] [--mcp-config PATH]... [ARGS...]
rio ext enable NAME       # installed module (rio_web), file, or package dir
rio ext disable NAME
```

See [Extensions API (v1)](extensions.md) for the full Python API.

## `rio snapshot`

Creates, lists, and restores git-safe out-of-repo workspace snapshots stored under
`~/.local/state/rio/snapshots/`. Snapshots never modify the project's `.git/` directory, skip files
ignored by the workspace's `.gitignore` files, dependency and cache dirs such as `.venv/` and
`node_modules/`, symlinks, and files over 1 MiB, and keep the
newest 50 snapshots per workspace.

```text
rio snapshot create [--cwd PATH] [--label TEXT] [--format compact|json]
rio snapshot list [--cwd PATH] [--format compact|json]
rio snapshot diff SNAPSHOT_ID [--cwd PATH] [--format compact|json]
rio snapshot restore SNAPSHOT_ID [--cwd PATH] [--force] [--format compact|json]
```

`diff` prints a unified diff of what changed since the snapshot: to the post-run tree once the run
has finished, or to the workspace now while it runs. Binary files are named, not shown.

`restore` checks for post-run local edits and refuses to overwrite conflicted files unless
`--force` is passed.

## `rio steer`

Sends human steering messages to a running Rio agent's inbox
(the `~/.local/state/rio/runs/<run_id>/inbox/` Maildir). The running agent receives the message automatically
on its next `python` tool result, or by reading `/mnt/inbox`.

```text
rio steer --list [--format compact|json]
rio steer [--cwd PATH] [--from SENDER] [--source human|agent|system] \
          [--kind steer|notify] [--priority normal|high|interrupt] [--format compact|json] [SESSION_ID] MESSAGE...
```

When `SESSION_ID` is omitted, Rio matches the active run whose working directory equals `--cwd`
(defaulting to the current directory). A message for a run that is not running (for
example an ACP session between turns) is queued in its Maildir and delivered on its next
turn; `rio steer` says so instead of `Steered`.

| Option | Description |
| --- | --- |
| `--list` | List active Rio runs (`run_id`, `pid`, `cwd`, `started_at`). |
| `SESSION_ID` | First argument: a session ID from `rio session --list`, or an ID prefix of 8 or more hex digits. Any other first word starts the message. |
| `--cwd PATH` | Match the most recent active run in `PATH` (default: current directory). |
| `--from SENDER` | Sender label (default: `human`). |
| `--source human\|agent\|system` | Event source (default: `human`). |
| `--kind steer\|notify` | Event kind (default: `steer`). |
| `--priority normal\|high\|interrupt` | Event priority (default: `high`). |
| `--format compact\|json` | Output format (default: `compact`). |

## `rio session`

Inspects the full persisted history (task, thinking traces, tool calls, tool results,
assistant messages, extension entries, and usage/duration metrics) of a live or completed
session stored under `~/.local/state/rio/runs/<run_id>/`.

```text
rio session [SESSION_ID] [--format compact|json]
rio session --list [--limit N] [--format compact|json]
```

`SESSION_ID` accepts a full run ID, a unique prefix (such as the 8-character ID shown in
the status bar), `session:<id>` copied directly from the status bar, or `last` / omitted
for the most recent session.

| Option | Description |
| --- | --- |
| `SESSION_ID` | Full ID, unique prefix, `session:<id>`, or omitted/`last` for the latest session. |
| `--list` | List recent recorded sessions newest-first. |
| `--limit N` | Maximum sessions to show with `--list` (default: 20). |
| `--format compact\|json` | Output format (default: `compact`). |

## Environment Variables

| Variable | Surface | Purpose |
| --- | --- | --- |
| `RIO_PROGRAM_STATUS` | `rio run` | Set `1` or `0` to force OSC 7501 status reporting on or off. |
| `RIO_PROGRESS` | `rio run` | Set `1` or `0` to force the live status bar / thinking block on or off (also disables custom `register_ui` UIs when `0`; `compact` mode only). |
| `RIO_STATUS_BAR` | `rio run` | Override the human-mode top status bar template (default: `{session} \| {tokens} \| {cost} \| {duration}`; `""` hides it). `RIO_FINAL_OUTPUT` is also accepted as a legacy fallback. |
| `RIO_MCP_SOCKET_TOKEN` | `rio acp` -> `rio mcp` | Per-session bearer token for `--mcp-socket` (stripped from `/cmd/` by default). |
| `RIO_EXT_FLAGS` | `rio run` -> `rio mcp` | JSON object forwarding parsed extension CLI flag values into `rio mcp`. |

## `rio version`

Prints the installed version (`{"version": "..."}` with `--format json`).
