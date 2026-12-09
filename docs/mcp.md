# MCP Extensions

In addition to core stdio MCP (`initialize`, `ping`, `tools/list`, `tools/call`), Rio implements three official Model Context Protocol extensions.

## Capability Advertisement

`rio mcp` advertises its supported extensions in `initialize` and `server/discover`:

```json
{
  "capabilities": {
    "tools": {},
    "resources": {},
    "extensions": {
      "io.modelcontextprotocol/tasks": {},
      "io.modelcontextprotocol/skills": {
        "directoryRead": true
      }
    }
  }
}
```

## OAuth Client Credentials (`ext-auth`)

**Extension ID**: `io.modelcontextprotocol/oauth-client-credentials` (`src/rio/mcp_oauth.py`, `src/rio/mcp_client.py`)

Allows Streamable HTTP MCP servers to authenticate headless without browser interaction:

1. On HTTP `401` with `oauth` configured, Rio parses the `WWW-Authenticate: Bearer ...` challenge.
2. Fetches **RFC 9728** Protected Resource Metadata (`resource_metadata` hint, path-scoped well-known URI, or root `/.well-known/oauth-protected-resource`) and verifies that `resource` matches the server URL.
3. Fetches **RFC 8414** or **OpenID Connect** Authorization Server Metadata and verifies that `issuer` matches.
4. Enforces `https://` for all discovery and token URLs (loopback `localhost`, `127.0.0.1`, `::1` allowed for local testing).
5. Requests a token with `grant_type=client_credentials` and RFC 8707 `resource`, authenticating via:
   - **`private_key_jwt`** (RFC 7523): signed JWT assertion using RSA (`RS256`) or ECDSA (`ES256`, `ES384`, `ES512`) from `privateKeyFile`, optional `kid` from `keyId`.
   - **`client_secret_post`**: `client_id` and `client_secret` in form body.
   - **`client_secret_basic`**: HTTP Basic authentication header.
6. Retries the original MCP request **at most once** with `Authorization: Bearer <token>`. A second `401` for the same request fails closed rather than looping (`specs/mcp_oauth.py`). A later `401` (for example after the token expires) fetches a fresh token the same way.

A stdio server that exits or breaks the protocol is reconnected on the next call. Server-to-client `ping` gets `{}`; other server-to-client requests get `-32601`.

## Tasks (`ext-tasks`)

**Extension ID**: `io.modelcontextprotocol/tasks` (`src/rio/mcp_tasks.py`, `src/rio/mcp.py`, `src/rio/mcp_client.py`)

Enables server-directed asynchronous task handles for long-running `tools/call` operations (2026-07-28 revision):

- **Strict capability gating**: `rio mcp` never returns `CreateTaskResult` (`resultType: "task"`) unless the caller declares `io.modelcontextprotocol/tasks` in `params._meta["io.modelcontextprotocol/clientCapabilities"]["extensions"]`.
- **Server methods**:
  - `tools/call` (task-augmented): returns `{"resultType": "task", "taskId": ..., "status": "working", "createdAt": ..., "lastUpdatedAt": ..., "ttlMs": ..., "pollIntervalMs": ...}` immediately while Small Python executes in a background thread.
  - `tasks/get`: returns `{"resultType": "complete", ...DetailedTask}` including `result` when `completed` or `error` when `failed`. Unknown `taskId` returns `-32602`.
  - `tasks/cancel`: cooperatively cancels a working task and transitions it to `cancelled`; terminal states (`completed`, `failed`, `cancelled`) remain immutable.
  - `tasks/update`: rejects requests when a task is not in `input_required` (`-32602`).
- **Client support**: `McpClient` advertises `io.modelcontextprotocol/tasks` on `initialize` and per-request `_meta`. When a remote server returns `resultType: "task"`, calling `/mnt/mcp/<server>/<tool>` automatically polls `tasks/get` (honoring `pollIntervalMs`) until completion, failure, or cancellation. `task_get()` and `task_cancel()` are also exposed on `McpClient`.

## Skills (`ext-skills`)

**Extension ID**: `io.modelcontextprotocol/skills` (`src/rio/mcp_skills.py`, `src/rio/mcp.py`, `src/rio/mcp_client.py`)

Publishes local [Agent Skills](https://agentskills.io/) directories over MCP Resources (`skill://` URIs) and consumes remote MCP skill catalogs with SHA-256 verification:

- **Server discovery**: `rio mcp` scans `<cwd>/.agents/skills/` and `<cwd>/.claude/skills/` for `SKILL.md` files, parses frontmatter, rejects symlinks escaping the skill root, and computes `sha256:<hex>` digests and byte sizes for every file in each skill directory.
- **Server methods**:
  - `skills/list`: paginated list of `Skill` entries (`uri`, `frontmatter`, `resources` manifest) with `resultType: "complete"`, `ttlMs`, and `cacheScope`.
  - `skills/get`: returns one `Skill` entry by `SKILL.md` URI, or `-32602` if unknown.
  - `resources/list` and `resources/read`: serves skill files as UTF-8 `text` or base64 `blob`.
  - `resources/directory/read`: returns direct children (`inode/directory` for subdirectories), gated by `directoryRead: true`.
- **Client integrity**: `McpClient` only calls `skills/list` / `skills/get` when the server advertises `io.modelcontextprotocol/skills`, and only calls `resources/directory/read` when `directoryRead: true`. Reading `/mnt/skills/<server>/<path>` verifies every read against the held SHA-256 digest and raises an error on mismatch (`specs/mcp_skills.py`).

## Live MCP Event Client & Steering Notifications

`McpClient` (`src/rio/mcp_client.py`) acts as a live MCP event client for both stdio and Streamable HTTP servers:

- **Stdio background reader**: each connected stdio server runs a dedicated reader thread that demultiplexes JSON-RPC responses by `id` while forwarding every server-initiated notification (messages with `"method"` and no `"id"`) immediately to `EventInbox`.
- **Streamable HTTP SSE**: server-initiated notifications interleaved inside `text/event-stream` responses are dispatched identically.
- **Subscriptions**: `McpClient.listen(server)`, `subscribe(server, uri)` (`resources/subscribe`), and `unsubscribe(server, uri)` (`resources/unsubscribe`) are exposed to Small Python via `/mnt/inbox/subscribe` and `/mnt/inbox/unsubscribe`.
- **Notification mapping**:
  - `notifications/message` -> `source="mcp"`, `kind="mcp_notification"` (`priority="high"` for `warning`/`error`/`critical`).
  - `notifications/resources/updated`, `notifications/tools/list_changed`, `notifications/progress`, and custom `notifications/*` -> `source="mcp"`, `kind="mcp_notification"`.
  - `notifications/rio/steer` -> `source="agent"`, `kind="steer"` (using `params.body` or `params.message`).
- **Inbound steering on `rio mcp`**: `rio mcp` also accepts `notifications/rio/steer` (notification, no JSON-RPC reply) and `rio/steer` (request returning `{"ok": true, "id": "..."}`) directly on stdin.
