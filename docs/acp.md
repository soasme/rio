# ACP v1 (Editors)

`rio acp` exposes Rio over the [Agent Client Protocol v1](https://agentclientprotocol.com/) using newline-delimited JSON-RPC 2.0 on stdin and stdout. Editors spawn `rio acp` as a local child process; stdout is reserved strictly for protocol frames and diagnostics go to stderr.

## Editor Setup

First install Rio, make sure your chosen agent CLI is installed and logged in on the host, and find Rio's absolute path:

```bash
uv tool install rio
command -v rio
```

### Zed

Add a custom external agent in Zed's settings (`Agent Settings -> External Agents -> Add Custom Agent`):

```json
{
  "agent_servers": {
    "Rio": {
      "type": "custom",
      "command": "/absolute/path/to/rio",
      "args": ["acp", "--agent", "claude"],
      "env": {}
    }
  }
}
```

### JetBrains AI Assistant

Add Rio to `acp.json`:

```json
{
  "agent_servers": {
    "Rio": {
      "command": "/absolute/path/to/rio",
      "args": ["acp", "--agent", "codex"],
      "env": {}
    }
  }
}
```

Pass `-m MODEL` in `args` to select a specific model for the underlying agent CLI.

## Protocol Methods

| Method | Kind | Behavior |
| --- | --- | --- |
| `initialize` | Request | Negotiates `protocolVersion: 1`, returns `agentCapabilities` (`mcpCapabilities: {"http": true, "sse": false}`, `promptCapabilities: {"embeddedContext": true}`) and `agentInfo`. Duplicate `initialize` returns `-32600`. |
| `session/new` | Request | Requires `initialize` first (`-32002` otherwise). Validates `cwd` (existing absolute directory), optional `mcpServers`, and optional initial `configOptions`. Creates `~/.local/state/rio/runs/<sessionId>/` and returns `{"sessionId": "...", "configOptions": [...], "modes": {...}}`. |
| `session/set_config_option` | Request | Updates `agent`, `model`, `thought_level`, `snapshots`, or `ext:<flag>` on an open session (`-32602` on invalid `configId` or unsupported value), emits `config_option_update` (and `current_mode_update` when switching `agent`), and returns `{"configOptions": [...]}`. |
| `session/set_mode` | Request | Switches the active agent CLI (`claude`, `codex`, `gemini`, `agy`), cascades incompatible model/thinking values to `default`, and emits `current_mode_update` + `config_option_update`. |
| `session/prompt` | Request | Validates `sessionId` and content blocks (`text`, `resource_link`, text `resource`). Rejects concurrent prompts on the same session (`-32000`). Runs the agent CLI with `rio mcp`, streams `session/update` notifications (`tool_call`, `tool_call_update`, and `agent_message_chunk`), and returns `{"stopReason": "end_turn"}` or `{"stopReason": "cancelled"}`. |
| `session/cancel` | Notification | Cancels the active prompt: sends `SIGTERM` to its subprocess group so `rio mcp` can stop `/cmd/` jobs, sockets, and external MCP servers, then `SIGKILL` after 5 seconds. |
| `session/close` | Request | Cancels any running prompt and releases the session (broker socket, threads). Idempotent: unknown sessions also return `{}`. Advertised as `agentCapabilities.sessionCapabilities.close`. |
| `_rio/steer` | Request or Notification | Appends a human steering message (`sessionId`, `body`/`message`, optional `sender`/`source`/`priority`) to the session's `inbox/` Maildir so the running agent picks it up on its next tool result or `/mnt/inbox` read without cancelling the turn. |

## Session Config Options (`agent`, `model`, `thought_level`, `snapshots`, `ext:*`)

`session/new` returns ACP v1 `configOptions` and `modes` (`SessionModeState`) so editors render native dropdowns and toggles:

| `configId` | Type | Category | Values & Behavior |
| --- | --- | --- | --- |
| `agent` | `select` | `mode` | `claude`, `codex`, `gemini`, `agy` (also exposed via `modes` / `session/set_mode`; descriptions note whether each binary is found via `PATH` fallback). Switching `agent` refreshes `model` and `thought_level` options and resets incompatible values to `default`. |
| `model` | `select` | `model` | `default` plus per-agent model list (overridable via `~/.config/rio/config.json` `"models"`). Also accepts any valid non-whitespace custom model identifier (`<= 128` chars). |
| `thought_level` | `select` | `thought_level` | Shown for CLIs supporting reasoning effort: `claude` & `agy` (`default`, `low`, `medium`, `high`, `xhigh`, `max` via `--effort`); `codex` (`default`, `low`, `medium`, `high`, `xhigh` via `-c model_reasoning_effort=...`). Omitted (and rejected with `-32602`) for `gemini`. |
| `snapshots` | `boolean` | `model_config` | Toggle per-turn git-safe workspace snapshots live in the session. |
| `ext:<flag>` | `boolean` | `model_config` | Automatically exposed for every boolean flag registered by loaded Rio extensions (`rio.register_flag(..., flag_type="bool")`). |

## Live Tool Updates, Extensions & Desktop `PATH` Fallback

Every ACP session owns a private `0600` Unix domain socket inside a `0700` temporary directory (`--mcp-socket`), authenticated with a 32-byte random hex bearer token passed via `RIO_MCP_SOCKET_TOKEN` (verified with `hmac.compare_digest` and stripped from `/cmd/` by `rio.shellenv`). Requests are capped at 256 KiB and support two actions:

- `{"token": "...", "action": "get_servers"}` — returns the session's literal `mcpServers` map in memory (never written to disk).
- `{"token": "...", "action": "event", "event": {...}}` — accepts whitelisted ACP `tool_call` (`ToolCallStart`) and `tool_call_update` (`ToolCallProgress`) payloads from `rio mcp` (for `python` calls, `direct` extension tools, and `/cmd/` jobs) and forwards them as `session/update` notifications **only while a prompt is active**.

```json
{
  "jsonrpc": "2.0",
  "method": "session/update",
  "params": {
    "sessionId": "<sessionId>",
    "update": {
      "sessionUpdate": "tool_call",
      "toolCallId": "rio-py-a1b2c3d4-0001",
      "title": "python: print(2 + 2)",
      "kind": "execute",
      "status": "in_progress",
      "rawInput": {"code": "print(2 + 2)"}
    }
  }
}
```

- **Extensions & snapshots**: `rio acp` loads extensions from `~/.config/rio/extensions/`, `~/.config/rio/config.json`, and `-e` / `--extension` flags, honoring `before_run`, `run_start`, and bounded `run_end` continuations, and automatically creates/finalizes workspace snapshots per turn when `"snapshots": true` is set in `~/.config/rio/config.json`.
- **Desktop `PATH` fallback**: GUI editors launched from macOS Finder or Dock often pass a minimal `PATH` (`/usr/bin:/bin`). Before spawning `claude`, `codex`, `gemini`, or `agy`, Rio appends `Path(sys.executable).parent`, `~/.local/bin`, `~/.npm-global/bin`, `~/.bun/bin`, `~/.volta/bin`, `~/.cargo/bin`, latest `~/.nvm/versions/node/*/bin`, `/opt/homebrew/bin`, `/opt/homebrew/sbin`, and `/usr/local/bin` without shadowing explicit `PATH` entries.

## Live Steering (`_rio/steer`)

ACP reserves un-prefixed method names, so Rio's extension method starts with `_`. Clients may send `_rio/steer` as either a JSON-RPC request (receiving `{"ok": true, "sessionId": "..."}`) or a notification (no reply):

```json
{
  "jsonrpc": "2.0",
  "id": 9,
  "method": "_rio/steer",
  "params": {
    "sessionId": "<sessionId>",
    "body": "Focus on parser tests first.",
    "sender": "human",
    "source": "human",
    "kind": "steer",
    "priority": "high"
  }
}
```

`body` (or alias `message`) must be a nonempty string without NUL bytes; `source` ∈ `{"human", "agent", "system"}`, `kind` ∈ `{"steer", "notify"}`, `priority` ∈ `{"normal", "high", "interrupt"}`. Invalid parameters or unknown `sessionId` return `-32602`. Valid messages are delivered to the `~/.local/state/rio/runs/<sessionId>/inbox/` Maildir; a message over 128 KiB returns `-32602`.

## Session MCP Servers

Clients may pass `mcpServers` in `session/new` using either **stdio** (`name`, `command`, `args`, `env`) or **Streamable HTTP** (`type: "http"`, `name`, `url`, `headers`), where `env` and `headers` are arrays of `{"name": "...", "value": "..."}` pairs.

- Duplicate names or collisions with `~/.config/rio/mcp.json` are rejected with `-32602` (a session's `<cwd>/.mcp.json` is loaded unless `--mcp-config` is given).
- Duplicate `env` or `headers` keys, invalid RFC 7230 HTTP header names, `\r`/`\n`/NUL control bytes, and URLs with userinfo, fragments, or port `0` are rejected with `-32602`.
- Values stay literal (never expanded from host environment variables).
- Session server definitions stay in memory and are delivered to `rio mcp` over a private `0600` Unix domain socket authenticated by `RIO_MCP_SOCKET_TOKEN` (which `/cmd/` strips by default); the socket is removed when `rio acp` closes.

## Limits & Wire Hygiene

- **Max frame size**: 16 MiB per incoming JSON-RPC line (`-32600` if exceeded).
- **Max open sessions**: 64 per `rio acp` process; at the limit, `session/new` closes the least recently used idle session (and fails only if all 64 are running a prompt).
- **Boolean options**: sent as `boolean` only when the client advertises `clientCapabilities.session.configOptions.boolean`; otherwise as an `on`/`off` `select`.
- **Max client MCP servers**: 64 per session.
- **Duplicate request IDs**: a second request reusing an active outstanding `id` is rejected with `-32600`.
- **Backpressured stdout writer**: a slow client makes output wait (at most 1024 queued messages) instead of ending the server; only a closed pipe stops it.
- **Sanitized errors**: unexpected exceptions return generic JSON-RPC errors without leaking headers, URLs, or environment variables.

The `initialize`-first, single-active-prompt, cancellation, and cleanup invariants are model-checked in `specs/acp_server.py`.
