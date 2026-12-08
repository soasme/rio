# Configuration

Rio configures external MCP servers and subprocess environment policies strictly from user-owned files under `~/.rio/` (or explicit ACP client requests). Repository files such as `<cwd>/.mcp.json` are never auto-loaded, so opening an untrusted checkout cannot execute commands or inject MCP servers.

## MCP Servers (`~/.rio/mcp.json`)

Rio connects external MCP servers into Small Python codemode lazily on first use. Define user-wide servers in `~/.rio/mcp.json` using the standard `mcpServers` object:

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

Each server entry must specify **either** `command` (stdio transport) **or** `url` (Streamable HTTP transport, `http://` or `https://`), never both. HTTP URLs must include a host and reject userinfo (`user:pass@`), fragments (`#...`), port `0`, and control characters. HTTP header names must be valid RFC 7230 tokens and values cannot contain `\r`, `\n`, or NUL bytes.

### Server Naming Rules

Server names must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`: start with an ASCII letter or digit, contain only letters, digits, `.`, `_`, or `-`, and be at most 128 characters.

### Environment Expansion

In `~/.rio/mcp.json`, `${VAR}` references inside `env`, `headers`, and `oauth` string fields expand from the host environment when loaded. Unset variables expand to the empty string.

## Command Environment Policy (`~/.rio/config.json`)

Commands submitted to `/rio/cmd` run with a filtered copy of the host environment so host API keys, secrets, and tokens do not leak to untrusted repository scripts or build tools.

By default (`inherit: "all"`), Rio drops any variable matching `*KEY*`, `*SECRET*`, or `*TOKEN*` (case-insensitive), including `RIO_MCP_SOCKET_TOKEN`. You can customize this policy only in user-owned `~/.rio/config.json`:

```json
{
  "env_policy": {
    "inherit": "all",
    "exclude": ["*KEY*", "*SECRET*", "*TOKEN*", "AWS_*"],
    "include_only": [],
    "set": {
      "CI": "1"
    }
  }
}
```

| Field | Default | Behavior |
| --- | --- | --- |
| `inherit` | `"all"` | `"all"` inherits host env minus `exclude`; `"core"` keeps only minimal POSIX/macOS vars (`PATH`, `HOME`, `USER`, `LANG`, `TERM`, `TMPDIR`, etc.); `"none"` starts empty. |
| `exclude` | `["*KEY*", "*SECRET*", "*TOKEN*"]` | Case-insensitive glob patterns removed after inheritance. |
| `include_only` | `[]` | When non-empty, keeps only matching variable names (still filtered by `exclude`). |
| `set` | `{}` | Explicit literal key/value overrides applied last. |

## Lifecycle Hooks (`~/.rio/config.json`)

Define user-owned lifecycle hooks under `"hooks"` in `~/.rio/config.json` (never loaded from a repository). Because hooks execute inside `rio mcp`, they apply uniformly across all supported agent CLIs (`claude`, `codex`, `gemini`, `agy`):

```json
{
  "hooks": {
    "timeout_s": 30,
    "pre_cmd": ["python3 ~/.rio/hooks/guard_cmd.py"],
    "post_cmd": [],
    "pre_mcp": ["python3 ~/.rio/hooks/guard_mcp.py"],
    "post_mcp": []
  }
}
```

- Each hook receives one JSON line on stdin (`event`, `cwd`, plus `command`/`timeout_s` for `cmd` hooks or `server`/`tool`/`arguments` for `mcp` hooks) and runs in its own process group with a strict timeout (`1` to `300` seconds, default `30`).
- A nonzero exit code or timeout from `pre_cmd` or `pre_mcp` blocks the operation before it starts and returns the hook's stderr/stdout message to the model as a `PermissionError`.
- `post_cmd` and `post_mcp` run after completion on a best-effort basis.

## Workspace Snapshots (`~/.rio/config.json`)

Set `"snapshots": true` in `~/.rio/config.json` (or pass `--snapshot` to `rio run`) to automatically capture an out-of-repo git snapshot before every `rio run` or `rio acp` turn and record the post-turn baseline on completion.

Snapshots live under `~/.rio/snapshots/<workspace-hash>/repo.git`, run git with `core.fsmonitor=false` and `core.hooksPath=/dev/null` (so untrusted `.git/config` files cannot execute hooks), skip `.git/`, `.venv/`, `node_modules/`, build caches, symlinks, and files larger than 1 MiB, and refuse to overwrite post-run local edits during `rio snapshot restore` unless `--force` is passed.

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

When an editor opens a session via `rio acp` (`session/new` with `mcpServers`), Rio validates the client-supplied list and holds it in memory behind a private `0600` Unix domain socket (`--mcp-socket`), authenticated by a per-session random bearer token in `RIO_MCP_SOCKET_TOKEN`.

- **Zero credentials on disk**: session MCP headers and env secrets are never written to a JSON file.
- **Literal values**: client-supplied `env` and `headers` are never expanded from `${VAR}` on the host, and duplicate keys are rejected.
- **No collisions**: session server names cannot duplicate each other or collide with names in `~/.rio/mcp.json`.
- **Clean teardown**: the Unix socket and its `0700` parent directory are removed when `rio acp` closes.
- **Sanitized errors**: transport failures never echo URLs, headers, or credentials.
