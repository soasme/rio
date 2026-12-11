# rio-sandbox

A [Rio](https://github.com/soasme/rio) extension that runs `/cmd` commands in an OS sandbox: Seatbelt (`sandbox-exec`) on macOS, [bubblewrap](https://github.com/containers/bubblewrap) (`bwrap`) on Linux.

Rio's core decides nothing about where commands run. This package is one choice; you can write your own `ExecutionBackend` the same way.

## Install

```bash
uv tool install rio --with rio-sandbox
```

Enable it in `~/.config/rio/config.json`:

```json
{"extensions": ["rio_sandbox"]}
```

or per run: `rio run -e rio_sandbox "..."`. On Linux, install `bwrap` (`apt install bubblewrap`). If the sandbox tool is missing, commands fail instead of running unsandboxed.

## Policy

`~/.config/rio/sandbox.json` (honours `XDG_CONFIG_HOME`); every key is optional:

```json
{
  "write": ["~/.cargo"],
  "deny_read": ["~/work/secrets"],
  "net": "deny"
}
```

| Key | Meaning | Default |
| --- | --- | --- |
| `write` | Extra paths a command may write | Workspace, a per-run `TMPDIR`, `~/.cache`, `~/Library/Caches`. Shared temp dirs (`/tmp`, macOS `/var/folders`) are not writable; on Linux `/tmp` is a private tmpfs. |
| `deny_read` | Extra paths a command may not read or write | `~/.ssh`, `~/.aws`, `~/.azure`, `~/.gnupg`, `~/.kube`, `~/.docker/config.json`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, `~/.config/gh`, `~/.config/gcloud`, `~/Library/Keychains` |
| `net` | `"allow"` or `"deny"` network for commands; `"deny"` also closes Rio's `/net` | `"allow"` |

Lists extend the defaults. Everything else is readable.

## Scope

- Only `/cmd` commands (and `/net` with `"net": "deny"`) are sandboxed. The model's `python` code is already limited to the workspace by Rio, and external MCP servers you configure run as you.
- Network is all or nothing; per-host rules need a proxy.
- On Linux, unprivileged user namespaces must be allowed for `bwrap`.
