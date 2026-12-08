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
| `session/new` | Request | Requires `initialize` first (`-32002` otherwise). Validates `cwd` (existing absolute directory) and optional `mcpServers`. Creates `~/.rio/runs/<sessionId>/` and returns `{"sessionId": "..."}`. |
| `session/prompt` | Request | Validates `sessionId` and content blocks (`text`, `resource_link`, text `resource`). Rejects concurrent prompts on the same session (`-32000`). Runs the agent CLI with `rio mcp`, streams `session/update` (`agent_message_chunk`), and returns `{"stopReason": "end_turn"}` or `{"stopReason": "cancelled"}`. |
| `session/cancel` | Notification | Cancels the active prompt by terminating its subprocess group cleanly. |

## Session MCP Servers

Clients may pass `mcpServers` in `session/new` using either **stdio** (`name`, `command`, `args`, `env`) or **Streamable HTTP** (`type: "http"`, `name`, `url`, `headers`), where `env` and `headers` are arrays of `{"name": "...", "value": "..."}` pairs.

- Duplicate names or collisions with `~/.rio/mcp.json` are rejected with `-32602` (`<cwd>/.mcp.json` is never loaded).
- Duplicate `env` or `headers` keys, invalid RFC 7230 HTTP header names, `\r`/`\n`/NUL control bytes, and URLs with userinfo, fragments, or port `0` are rejected with `-32602`.
- Values stay literal (never expanded from host environment variables).
- Session server definitions stay in memory and are delivered to `rio mcp` over a private `0600` Unix domain socket authenticated by `RIO_MCP_SOCKET_TOKEN` (which `/rio/cmd/` strips by default); the socket is removed when `rio acp` closes.

## Limits & Wire Hygiene

- **Max frame size**: 16 MiB per incoming JSON-RPC line (`-32600` if exceeded).
- **Max open sessions**: 64 per `rio acp` process.
- **Max client MCP servers**: 64 per session.
- **Duplicate request IDs**: a second request reusing an active outstanding `id` is rejected with `-32600`.
- **Bounded stdout writer**: a stalled client cannot block cancellation or exhaust memory.
- **Sanitized errors**: unexpected exceptions return generic JSON-RPC errors without leaking headers, URLs, or environment variables.

The `initialize`-first, single-active-prompt, cancellation, and cleanup invariants are model-checked in `specs/acp_server.py`.
