# MCP Configuration

Rio connects external MCP servers into Small Python codemode lazily on first use. Servers can be configured globally, per project, or supplied per session by an ACP editor client.

## Configuration Files

Rio reads two optional JSON files using the standard `mcpServers` object:

1. `~/.rio/mcp.json` — user-wide defaults.
2. `<cwd>/.mcp.json` — project-scoped servers; entries override global servers with the same name.

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/workspace"],
      "env": {
        "LOG_LEVEL": "${MCP_LOG_LEVEL}"
      }
    },
    "docs": {
      "url": "https://mcp.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${DOCS_TOKEN}"
      }
    }
  }
}
```

Each server entry must specify **either** `command` (stdio transport) **or** `url` (Streamable HTTP transport, `http://` or `https://`), never both.

### Server Naming Rules

Server names must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`: start with an ASCII letter or digit, contain only letters, digits, `.`, `_`, or `-`, and be at most 128 characters.

### Environment Expansion

In `~/.rio/mcp.json` and `<cwd>/.mcp.json`, `${VAR}` references inside `env`, `headers`, and `oauth` string fields expand from the host environment when loaded. Unset variables expand to the empty string.

## OAuth Client Credentials

HTTP MCP servers can declare an `oauth` object for the `io.modelcontextprotocol/oauth-client-credentials` extension (`ext-auth`). Supply either `clientSecret` or `privateKeyFile` (never both):

```json
{
  "mcpServers": {
    "internal-api": {
      "url": "https://api.example.com/mcp",
      "oauth": {
        "clientId": "${OAUTH_CLIENT_ID}",
        "clientSecret": "${OAUTH_CLIENT_SECRET}",
        "scope": "mcp:read mcp:write"
      }
    },
    "private-jwt-api": {
      "url": "https://secure.example.com/mcp",
      "oauth": {
        "clientId": "rio-agent",
        "privateKeyFile": "~/.rio/keys/mcp-client.pem",
        "keyId": "key-2026-01"
      }
    }
  }
}
```

When the server responds with HTTP `401`, Rio discovers RFC 9728 Protected Resource Metadata and RFC 8414 / OIDC Authorization Server Metadata, requests a token with `grant_type=client_credentials` and RFC 8707 `resource`, and retries once. See [MCP Extensions](../protocols/mcp-extensions.md) for details.

## ACP Per-Session Servers

When an editor opens a session via `rio acp` (`session/new` with `mcpServers`), Rio validates the client-supplied list and writes a private `0600` JSON file (`acp-mcp.json`) inside `~/.rio/runs/<sessionId>/`, passed to `rio mcp --mcp-config`.

- **Literal values**: client-supplied `env` and `headers` are never expanded from `${VAR}` on the host.
- **No collisions**: session server names cannot duplicate each other or collide with names in `~/.rio/mcp.json` or `<cwd>/.mcp.json`.
- **Clean teardown**: the private config file is unlinked when the ACP server closes.
- **Sanitized errors**: transport failures never echo URLs, headers, or credentials.
