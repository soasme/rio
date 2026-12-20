# Configuration

Rio configures subprocess environment policies strictly from user-owned files under `~/.config/rio/`. External MCP servers come from `~/.config/rio/mcp.json`, `<cwd>/.mcp.json` (or the `--mcp-config` files instead of it), and ACP client requests. An MCP server config can run commands, so open an untrusted checkout only in a container or VM.

## MCP Servers (`~/.config/rio/mcp.json`)

Rio connects external MCP servers into Small Python codemode lazily on first use. Define user-wide servers in `~/.config/rio/mcp.json` using the standard `mcpServers` object:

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

In `~/.config/rio/mcp.json`, `${VAR}` references inside `env`, `headers`, and `oauth` string fields expand from the host environment when loaded. Unset variables expand to the empty string.

## Command Environment Policy (`~/.config/rio/config.json`)

Commands submitted to `/cmd` run with a filtered copy of the host environment so host API keys, secrets, and tokens do not leak to untrusted repository scripts or build tools.

By default (`inherit: "all"`), Rio drops any variable matching `*KEY*`, `*SECRET*`, `*TOKEN*`, `*PASS*`, `*PWD*`, `*CREDENTIAL*`, `*AUTH*`, `*COOKIE*`, `*PRIVATE*`, `SSH_AUTH_SOCK`, `GPG_AGENT_INFO`, `KUBECONFIG`, `DATABASE_URL`, or `REDIS_URL` (case-insensitive), plus `RIO_MCP_SOCKET_TOKEN`. Git identity (`GIT_AUTHOR_*`, `GIT_COMMITTER_*`), `PWD`, and `OLDPWD` are kept. You can customize this policy only in user-owned `~/.config/rio/config.json`:

```json
{
  "env_policy": {
    "inherit": "all",
    "drop_secrets": true,
    "exclude": ["AWS_*"],
    "include_only": [],
    "set": {
      "CI": "1"
    }
  }
}
```

| Field | Default | Behavior |
| --- | --- | --- |
| `inherit` | `"all"` | `"all"` inherits host env; `"core"` keeps only minimal POSIX/macOS vars (`HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `LOGNAME`, `PATH`, `SHELL`, `TERM`, `TMPDIR`, `USER`, `TZ`); `"none"` starts empty. |
| `drop_secrets` | `true` | When `true`, drops the default secret patterns above (dropping `RIO_MCP_SOCKET_TOKEN` and host API secrets). Your `exclude` patterns always apply. |
| `exclude` | `[]` | Additional case-insensitive glob patterns removed after inheritance. |
| `include_only` | `[]` | When non-empty, keeps only matching variable names (still filtered by `drop_secrets` and `exclude`). |
| `set` | `{}` | Explicit literal key/value overrides applied last. |

## Lifecycle Hooks (`~/.config/rio/config.json`)

Define user-owned shell hooks under `"hooks"` in `~/.config/rio/config.json` (never loaded from a repository). They are the language-agnostic form of the [extension](extensions.md) `before_cmd`/`after_cmd`/`before_mcp`/`after_mcp` events: `rio mcp` installs them as a built-in `shell_hooks` extension that runs after any loaded extensions, so they apply uniformly across all agent CLIs (`claude`, `codex`, `gemini`, `agy`):

```json
{
  "hooks": {
    "timeout_s": 30,
    "pre_cmd": ["python3 ~/.config/rio/hooks/guard_cmd.py"],
    "post_cmd": [],
    "pre_mcp": ["python3 ~/.config/rio/hooks/guard_mcp.py"],
    "post_mcp": []
  }
}
```

- Each hook receives one JSON line on stdin (`event`, `cwd`, plus `command`/`timeout_s` for `cmd` hooks or `server`/`tool`/`arguments` for `mcp` hooks) and runs in its own process group with a strict timeout (`1` to `300` seconds, default `30`).
- A nonzero exit code or timeout from `pre_cmd` or `pre_mcp` blocks the operation before it starts and returns the hook's stderr/stdout message to the model as a `PermissionError` (`Extension before_cmd blocked: pre_cmd hook: <message>`).
- `post_cmd` and `post_mcp` run after completion on a best-effort basis.

## Workspace Snapshots (`~/.config/rio/config.json`)

Set `"snapshots": true` in `~/.config/rio/config.json` (or pass `--snapshot` to `rio run`) to automatically capture an out-of-repo git snapshot before every `rio run` or `rio acp` turn and record the post-turn baseline on completion.

Snapshots live under `~/.local/state/rio/snapshots/<workspace-hash>/repo.git`, run git with `core.fsmonitor=false`, `core.hooksPath=/dev/null`, and isolated config (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null`), skip files ignored by the workspace's `.gitignore` files, `.venv/`, `venv/`, `node_modules/`, `__pycache__/`, `.mypy_cache/`, `.pytest_cache/`, `.ruff_cache/`, `.tox/`, `.git/`, nested git repositories, symlinks, and files larger than 1 MiB, keep the newest 50 snapshots per workspace, and refuse to overwrite post-run local edits during `rio snapshot restore` unless `--force` is passed.

## Watchdog (`config.json`)

`rio run` and `rio acp` stop an agent CLI that makes no progress, so a run never hangs until restarted. Progress is a line on the CLI's stdout or a `python` or direct extension tool call. A running call holds the clock, so a call may use the whole `timeout_s` the model chose. After `watchdog_idle_s` seconds without progress (default `1800`), Rio stops the CLI's process group. `rio run` then exits with code `124` and a message on stderr, and `rio acp` ends the turn with an error. Set `"watchdog_idle_s": 0` to turn it off.

`rio mcp` keeps one file in `<run_dir>/busy/` while each call runs. A standalone `rio mcp` writes none. When stdout is not captured (`rio run` writing straight to a terminal), only tool calls count as progress.

## Extensions (`~/.config/rio/config.json` & `~/.config/rio/extensions/`)

Place Python extensions in `~/.config/rio/extensions/<name>.py` or `~/.config/rio/extensions/<pkg>/__init__.py`, or list explicit paths or installed module names in `~/.config/rio/config.json`:

```json
{
  "extensions": [
    "~/my-workflows/plan_mode.py",
    "~/my-workflows/pr_review",
    "rio_sandbox"
  ]
}
```

Repository directories (`<cwd>/.rio/extensions/`) are never auto-loaded. See [Extensions API (v1)](extensions.md) for the full contract.

## Network Policy (`~/.config/rio/config.json`)

Control `/net/` networking (TCP, UDP, TLS, `cs`, `dns`) under `"net_policy"` in `~/.config/rio/config.json` (never read from a repository):

```json
{
  "net_policy": {
    "enabled": true,
    "allow_hosts": [],
    "deny_hosts": ["*.internal"],
    "allow_metadata": false,
    "allow_non_loopback_bind": false
  }
}
```

- Cloud metadata and link-local addresses (`169.254.169.254`, `fd00:ec2::254`, `169.254.0.0/16`, `fe80::/10`, `metadata.google.internal`) are blocked unless `"allow_metadata": true`.
- `announce` binds only to loopback (`127.0.0.1` / `::1`; `*` maps to `127.0.0.1`) unless `"allow_non_loopback_bind": true`.
- **Scope**: `net_policy` governs `/net/` only. `/cmd/` subprocesses (for example `curl`) keep your normal network access, so this is not an egress firewall. For enforced egress control, run Rio in a container or VM with a network policy.

## ACP Model Catalog (`~/.config/rio/config.json`)

Override the model dropdown options shown in `rio acp` for any agent CLI under `"models"` in `~/.config/rio/config.json`:

```json
{
  "models": {
    "claude": ["opus", "sonnet", "haiku"],
    "codex": ["gpt-5.4", "gpt-5.3-codex", "o3"],
    "gemini": ["gemini-2.5-pro", "gemini-2.5-flash"]
  }
}
```

## Directory Layout

Rio follows the [XDG Base Directory](https://specifications.freedesktop.org/basedir-spec/latest/) layout: config in `$XDG_CONFIG_HOME/rio` (default `~/.config/rio`), runs and snapshots in `$XDG_STATE_HOME/rio` (default `~/.local/state/rio`). While only the legacy `~/.rio` exists, Rio keeps using it. To migrate:

```bash
mkdir -p ~/.config/rio ~/.local/state/rio
mv ~/.rio/runs ~/.rio/snapshots ~/.local/state/rio/ 2>/dev/null
mv ~/.rio/* ~/.config/rio/ && rmdir ~/.rio
```

| Path | Mode | Purpose |
| --- | --- | --- |
| `~/.config/rio/mcp.json` | user | Global external MCP server definitions (`${VAR}` expanded). |
| `~/.config/rio/config.json` | user | `env_policy`, `hooks`, `snapshots`, `watchdog_idle_s`, and `extensions` configuration. |
| `~/.config/rio/extensions/` | user | Auto-discovered Python extensions (`*.py` excluding `_*.py`, `<pkg>/__init__.py`). |
| `~/.local/state/rio/runs/<run_id>/out/` | user | Numbered full codemode outputs (`0001.txt`, ...) and `/cmd` outputs (`cmd-0001.txt`, ...). |
| `~/.local/state/rio/runs/<run_id>/inbox/` | `0700` dirs, `0600` files | Maildir steering and event inbox (Rio Event Protocol v1). |
| `~/.local/state/rio/runs/<run_id>/run.json` | `0600` | Active run registration (`run_id`, `pid`, `cwd`, `started_at`); removed on close. |
| `~/.local/state/rio/runs/<run_id>/meter.json` | `0600` | Live run meter metadata (start time, context size, tokens, cost) for UIs (`rio-web`) and tool-call event metadata. |
| `~/.local/state/rio/runs/<run_id>/entries.jsonl` | `0600` | Durable non-context entries written by extensions (`append_entry()`). |
| `~/.local/state/rio/snapshots/<hash>/` | user | Out-of-repo bare git store (`repo.git`); each snapshot is a ref under `refs/rio/snapshots/`. |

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
        "privateKeyFile": "~/.config/rio/keys/mcp-client.pem",
        "keyId": "key-2026-01"
      }
    }
  }
}
```

When the server responds with HTTP `401`, Rio discovers RFC 9728 Protected Resource Metadata and RFC 8414 / OIDC Authorization Server Metadata, requests a token with `grant_type=client_credentials` and RFC 8707 `resource`, and retries once. See [MCP & Extensions](mcp.md) for details.

## ACP Per-Session Servers

When an editor opens a session via `rio acp` (`session/new` with `mcpServers`), Rio validates the client-supplied list and holds it in memory behind a private `0600` Unix domain socket (`--mcp-socket`), authenticated by a per-session random bearer token in `RIO_MCP_SOCKET_TOKEN`.

- **Zero credentials on disk**: session MCP headers and env secrets are never written to a JSON file.
- **Literal values**: client-supplied `env` and `headers` are never expanded from `${VAR}` on the host, and duplicate keys are rejected.
- **No collisions**: session server names cannot duplicate each other or collide with names in `~/.config/rio/mcp.json`.
- **Clean teardown**: the Unix socket and its `0700` parent directory are removed when `rio acp` closes.
- **Sanitized errors**: transport failures never echo URLs, headers, or credentials.
