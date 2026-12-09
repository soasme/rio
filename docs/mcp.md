# MCP Extensions

In addition to core stdio MCP (`initialize`, `ping`, `tools/list`, `tools/call`), Rio implements parts of three official Model Context Protocol extensions.

## Protocol Version

Rio speaks MCP `2025-06-18` as server (`rio mcp`) and client (`McpClient`); it also accepts `2025-03-26` and `2024-11-05` from clients. It does not implement the `2026-06-30` base protocol. The extension shapes below (`server/discover`, `resultType`, `ttlMs`, per-request `clientCapabilities`) come from the extension drafts and are used on top of `2025-06-18`.

## Capability Advertisement

`rio mcp` advertises its supported extensions in `initialize` and `server/discover` (an alias of `initialize`):

```json
{
  "capabilities": {
    "tools": {},
    "resources": {},
    "extensions": {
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
4. Enforces `https://` for all discovery and token URLs. Plain `http://` loopback is allowed only when the MCP server itself is on loopback (local testing); a remote server can never point discovery or token URLs at loopback or unspecified hosts (`127.0.0.0/8`, `::1`, `0.0.0.0`, `*.localhost`, IPv4-mapped and integer forms).
5. Requests a token with `grant_type=client_credentials` and RFC 8707 `resource`, authenticating via:
   - **`private_key_jwt`** (RFC 7523): signed JWT assertion using RSA (`RS256`) or ECDSA (`ES256`, `ES384`, `ES512`) from `privateKeyFile`, optional `kid` from `keyId`.
   - **`client_secret_basic`**: HTTP Basic authentication header (preferred, RFC 6749 2.3.1).
   - **`client_secret_post`**: `client_id` and `client_secret` in form body, only when Basic is not offered.
6. Retries the original MCP request **at most once** with `Authorization: Bearer <token>`. A second `401` for the same request fails closed rather than looping (`specs/mcp_oauth.py`). A later `401` (for example after the token expires) fetches a fresh token the same way.

A stdio server that exits or breaks the protocol is reconnected on the next call. Server-to-client `ping` gets `{}`; other server-to-client requests get `-32601`.

## Tasks (`ext-tasks`)

**Extension ID**: `io.modelcontextprotocol/tasks`, [2026-07-28 revision](https://github.com/modelcontextprotocol/ext-tasks/blob/main/specification/2026-07-28/tasks.md) (`src/rio/mcp_client.py`). Client side only.

- **Server**: `rio mcp` does not advertise the extension, never returns `CreateTaskResult`, and answers `tasks/*` with `-32601`. The extension is not defined under `2025-06-18`, and over stdio a long `tools/call` already runs while `ping` and `notifications/cancelled` are read.
- **Client**: `McpClient` declares the extension in `initialize` capabilities and in each `tools/call`'s `params._meta["io.modelcontextprotocol/clientCapabilities"]`. Servers that follow the extension strictly will not create tasks for a `2025-06-18` session; for servers that do, `/mnt/mcp/<server>/<tool>` polls `tasks/get` (honouring `pollIntervalMs`) until `completed`, `failed`, or `cancelled`.
- **Giving up**: polling ends at the codemode call's `timeout_s` (300 s outside codemode) or on cancel. `input_required` fails at once, because rio does not answer server requests (`tasks/update` is never sent). In each case rio sends `tasks/cancel`.
- **HTTP headers**: over Streamable HTTP every message carries `Mcp-Method`; `tools/call`, `resources/read`, and `tasks/get` / `tasks/update` / `tasks/cancel` also carry `Mcp-Name` (tool name, URI, or `taskId`).
- **Not implemented**: `tasks/update`, `inputRequests`, `notifications/tasks`, and the `-32021` missing-capability error.

## Request Timeouts

A `tools/call` from codemode waits until the call's `timeout_s` or cancel; other requests wait 60 s. When rio stops waiting for a reply it sends `notifications/cancelled` with the `requestId`, and the codemode write raises `OSError`.

## Skills (`ext-skills`)

**Extension ID**: `io.modelcontextprotocol/skills` (`src/rio/mcp_skills.py`, `src/rio/mcp.py`, `src/rio/mcp_client.py`)

Publishes local [Agent Skills](https://agentskills.io/) directories over MCP Resources (`skill://` URIs) and consumes remote MCP skill catalogs with SHA-256 verification:

- **Server discovery**: `rio mcp` scans `<cwd>/.agents/skills/` and `<cwd>/.claude/skills/` for `SKILL.md` files, serves frontmatter verbatim, rejects symlinks escaping the skill root, and computes `sha256:<hex>` digests and byte sizes for every file in each skill directory. A skill is served whole or not at all (see [Skills](skills.md)).
- **Server methods**:
  - `skills/list`: paginated list of `Skill` entries (`uri`, `frontmatter`, `resources` manifest) with `resultType: "complete"`, `ttlMs`, and `cacheScope`.
  - `skills/get`: returns one `Skill` entry by `SKILL.md` URI, or `-32602` if unknown.
  - `resources/list` and `resources/read`: serves skill files as UTF-8 `text` or base64 `blob`.
  - `resources/directory/read`: returns direct children (`inode/directory` for subdirectories), gated by `directoryRead: true`.
- **Client integrity**: `McpClient` only calls `skills/list` / `skills/get` when the server advertises `io.modelcontextprotocol/skills`, and only calls `resources/directory/read` when `directoryRead: true`. Reading `/mnt/skills/<server>/<path>` verifies every read against the held byte size and SHA-256 digest and raises an error on mismatch (`specs/mcp_skills.py`).

## Live MCP Event Client & Steering Notifications

`McpClient` (`src/rio/mcp_client.py`) acts as a live MCP event client for both stdio and Streamable HTTP servers:

- **Stdio background reader**: each connected stdio server runs a dedicated reader thread that demultiplexes JSON-RPC responses by `id` while forwarding every server-initiated notification (messages with `"method"` and no `"id"`) immediately to `EventInbox`.
- **Streamable HTTP SSE**: server-initiated notifications interleaved inside `text/event-stream` responses are dispatched identically.
- **Subscriptions**: `McpClient.listen(server)`, `subscribe(server, uri)` (`resources/subscribe`), and `unsubscribe(server, uri)` (`resources/unsubscribe`) are exposed to Small Python via `/mnt/inbox/subscribe` and `/mnt/inbox/unsubscribe`.
- **Notification mapping**:
  - `notifications/message` -> `source="mcp"`, `kind="mcp_notification"` (`priority="high"` for `warning`/`error`/`critical`).
  - `notifications/resources/updated`, `notifications/tools/list_changed`, `notifications/progress`, and custom `notifications/*` -> `source="mcp"`, `kind="mcp_notification"`.
  - `notifications/rio/steer` -> `source="agent"`, `kind="steer"` (using `params.body` or `params.message`).
- **Inbound steering on `rio mcp`**: `rio mcp` also accepts the request `rio/steer` (returning `{"ok": true, "id": "..."}`) directly on stdin.
