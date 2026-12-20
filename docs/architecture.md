# Architecture

Rio gives a frontier model a lean runtime description and one Small Python tool
(`python`), and leaves the decisions to it. Rio does not call models itself. Each
agent CLI keeps its own harness, login and model client; Rio only shapes what the
model sees and provides the tool.

```mermaid
flowchart LR
    E[Editor / ACP Client] -->|ACP v1 JSON-RPC| P[rio acp]
    P --> A[Agent CLI]
    R[rio run / rio ext] -->|headless argv, prompt, extensions| A
    A -->|tools/call python| M[rio mcp]
    M -->|std=False, cwd + /tmp + /| S[Small Python]
    S -->|open /mnt/mcp & /mnt/skills| X[External MCP servers]
    X -.->|live notifications| I[inbox/ Maildir / EventInbox]
    H[rio steer / Peer Agent] -->|NDJSON| I
    I -->|piggyback + /mnt/inbox| M
    M -->|full output & entries| O[run dir]
```

## Modules

| Module | Job |
| --- | --- |
| `rio.tools` | Run one Small Python codemode call: `std=False` (builtins only), closure-wrapped `open()`, model-chosen timeout, bounded output. |
| `rio.cmd` | Run asynchronous `/cmd/<id>` background command jobs in isolated process groups with filtered environments and timeout/cancel cleanup. |
| `rio.shellenv` | Filter host secrets (`*KEY*`, `*SECRET*`, `*TOKEN*`) out of `/cmd/` subprocess environments using `~/.config/rio/config.json`. |
| `rio.hooks` | Install user-only `pre_cmd` / `post_cmd` / `pre_mcp` / `post_mcp` shell hooks from `~/.config/rio/config.json` as the built-in `shell_hooks` extension. |
| `rio.snapshots` | Out-of-repo bare-git workspace snapshots under `~/.local/state/rio/snapshots/` with conflict-checked rollback. |
| `rio.inbox` | Human steering (`rio steer`, ACP `_rio/steer`) and live MCP event inbox (`/mnt/inbox`). |
| `rio.extensions` | Stable Python Extension API (v1): typed lifecycle guards/transforms, custom `/mnt/<ns>/` VFS mounts, `codemode`/`direct` tools, dynamic MCP servers, workflow commands, and CLI flags. |
| `rio.vfs` | Plan 9-style [OAFS v1](oafs.md) virtual `/` filesystem (`/dev/`, `/env/`, `/cmd/`, `/net/`, `/mnt/`) and directory reads. |
| `rio.meter` | Track context size, tokens, cost, and elapsed time from agent CLI events in `meter.json` for UIs and out-of-band event metadata. |
| `rio.watchdog` | Stop an agent CLI after `watchdog_idle_s` without stdout or tool-call progress; `rio mcp` marks running calls in `busy/`. |
| `rio.verify` | Completion gate: run the `--verify` command after the agent exits 0 and send failures back to the same session, up to 3 times. |
| `rio.mcp` | Serve `python` and `io.modelcontextprotocol/skills` over stdio MCP. |
| `rio.mcp_client` | Connect external stdio and Streamable HTTP MCP servers behind `/mnt/mcp/` and `/mnt/skills/`; poll `io.modelcontextprotocol/tasks` results. |
| `rio.mcp_oauth` | MCP OAuth Client Credentials (`client_secret_basic`, `client_secret_post`, `private_key_jwt`). |
| `rio.mcp_skills` | Local skill catalog (`skills/list`, `skills/get`, `resources/read`, `resources/directory/read`) and SHA-256 verification. |
| `rio.acp` | Expose Rio over Agent Client Protocol v1 (`initialize`, `session/new`, `session/prompt`, `session/cancel`, streaming `tool_call` / `tool_call_update` and `agent_message_chunk`, per-session `mcpServers`). |
| `rio.agents` | Build the headless command, lean system prompt, environment, desktop `PATH` fallback, and config files for each CLI. |
| `rio.api` | Stable high-level Python library API (`run`, `Session`, `exec_code`, `RunResult`, `steer`, `list_runs`). |
| `rio.cli` | `rio run`, `rio mcp`, `rio acp`, `rio ext`, `rio snapshot`, `rio steer`, `rio version` (`--format compact\|json`). |

## Per agent

| Agent | Headless | Prompt | Built-in tools | Rio's tool |
| --- | --- | --- | --- | --- |
| `claude` | `-p` | `--system-prompt` | off (`--tools ""`) | `--mcp-config`, `--strict-mcp-config`, `--allowedTools mcp__rio__python` |
| `codex` | `exec`, approvals and sandbox bypassed | `developer_instructions` | shell off (`features.shell_tool`, `features.unified_exec`) | `-c mcp_servers.rio.*` |
| `gemini` | `--prompt`, `--yolo`, `--skip-trust` | `GEMINI_SYSTEM_MD` | excluded in settings | settings file via `GEMINI_CLI_SYSTEM_SETTINGS_PATH` |
| `agy` | `-p`, `--dangerously-skip-permissions` | prepended to the task | kept | `.agents/mcp_config.json` in the workspace |

For `claude`, `codex`, and `gemini`, Rio raises the CLI's MCP tool timeout to one
day so the model's `timeout_s` decides; `agy` runs with `--print-timeout 0s`.

For `agy`, Rio writes `.agents/mcp_config.json` for the run and restores the
previous file with its permissions (or removes its own) when the CLI exits, including on
`SIGTERM`/`SIGHUP`. A second concurrent `agy` run in the same workspace fails instead of
overwriting the first run's file. Gemini's system settings
file replaces any admin system settings for that run.

## External MCP servers and extensions

External MCP servers are configured in user-owned `~/.config/rio/mcp.json` and in
`<cwd>/.mcp.json` (or the `--mcp-config` files instead of it) using the standard
`mcpServers` object (`${VAR}` expands from the host environment in `~/.config/rio/mcp.json`). HTTP servers may include an `oauth` object
(`clientId` plus `clientSecret` or `privateKeyFile`) for the MCP OAuth Client
Credentials extension. Over `rio acp`, clients may also supply per-session stdio
or Streamable HTTP servers in `session/new` (`mcpServers`); their environment values
and HTTP headers stay literal, pass RFC 7230 / URL validation, cannot collide with
`~/.config/rio/mcp.json`, and are delivered over an in-memory `0600` Unix domain socket
authenticated by `RIO_MCP_SOCKET_TOKEN` rather than written to disk.
Connections open lazily on first use; stdio servers run in their own process group
and are terminated cleanly when `rio mcp` exits.

Rio implements three official MCP extensions on both server and client where
applicable:

- **`io.modelcontextprotocol/oauth-client-credentials` (`ext-auth`)**: RFC 9728 /
  RFC 8414 / OIDC discovery with `client_secret_basic`, `client_secret_post`, and
  RFC 7523 `private_key_jwt` (RSA / ECDSA) on HTTP 401.
- **`io.modelcontextprotocol/tasks` (`ext-tasks`)**: client side only. When an
  external server answers `tools/call` with a task, `rio.mcp_client` polls `tasks/get`
  and sends `tasks/cancel` when it gives up. `rio mcp` never creates tasks.
- **`io.modelcontextprotocol/skills` (`ext-skills`)**: serves project skills under
  `.agents/skills/` and `.claude/skills/` via `skills/list`, `skills/get`,
  `resources/read`, and `resources/directory/read` (`directoryRead: true`), with
  SHA-256 digest verification on client reads.

## Runs

Each run or ACP session gets `~/.local/state/rio/runs/RUN_ID/`. `out/` holds the full output of
each codemode call (`0001.txt`, ...) and `/cmd` job (`cmd-0001.txt`, ...); generated
settings and prompt files sit beside it, along with the `inbox/` Maildir (steering and
MCP events), `0600` `run.json` (active run registration, removed on close) with `run.lock` (held by a live run via `flock`, so liveness survives PID reuse), and `0600`
`entries.jsonl` (durable extension entries), and `0600` `meter.json` (live run meter metadata for UIs such as `rio-web`). ACP session MCP credentials stay in memory
behind a `0600` Unix socket that is removed when the ACP server closes. Optional
out-of-repo snapshots live under `~/.local/state/rio/snapshots/<workspace-hash>/`. Conversation
history and usage belong to the agent CLI. Rio records the CLI's session ID in `run.json`
(`agent_session_id`; Rio assigns Claude Code's with `--session-id`, Codex reports its own),
so `rio run --resume RUN` continues that session (`claude --resume`, `codex exec resume`) in
the same run dir. A new `rio mcp` numbers output files after the highest one already there.

## Safety

Small Python runs each call in its own worker process with `std=False` and mounts
only `cwd`, a fresh per-call `/tmp`, and `/` (no shell/bash tool). Untrusted
repository files (`<cwd>/.rio/extensions/`, `<cwd>/.git/config`)
are never auto-loaded or executed by Rio's loader or snapshot store; `/cmd/`
subprocesses drop `*KEY*`, `*SECRET*`, and `*TOKEN*` environment variables by default
(configurable only via `~/.config/rio/config.json`); and extension `before_*` guards fail
closed on block or error. However, approvals are turned off on the agent CLI,
codemode can write files inside `cwd` and submit commands via `/cmd`, and
user-configured external stdio MCP servers and extensions run with your user
permissions. Use a container or VM for untrusted repositories or untrusted MCP servers.
