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
  "net": ["github.com", "pypi.org", "*.pythonhosted.org"]
}
```

| Key | Meaning | Default |
| --- | --- | --- |
| `write` | Extra paths a command may write | Workspace, a per-run `TMPDIR`, `~/.cache`, `~/Library/Caches`. Shared temp dirs (`/tmp`, macOS `/var/folders`) are not writable; on Linux `/tmp` is a private tmpfs. |
| `deny_read` | Extra paths a command may not read or write | `~/.ssh`, `~/.aws`, `~/.azure`, `~/.gnupg`, `~/.kube`, `~/.docker/config.json`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, `~/.config/gh`, `~/.config/gcloud`, `~/Library/Keychains`, and Rio's config directory (always) |
| `net` | `"allow"`, `"deny"`, or a list of host patterns (`fnmatch`: `*.pypi.org` matches subdomains only) | `"allow"` |
| `repos` | Grants per workspace, written by `rio ext run sandbox-grant` | none |

Lists extend the defaults. Everything else is readable.

## Network

| `net` | Commands | Rio's `/net` |
| --- | --- | --- |
| `"allow"` | Unrestricted | Rio's `net_policy` |
| `"deny"` | No network | Closed |
| `["host", ...]` | Only through a host-filtering proxy | Rio's `net_policy` (set `net_policy.allow_hosts` in `config.json` to match) |

With a host list, the sandbox blocks all network traffic except a port to the proxy, and `HTTP_PROXY`/`HTTPS_PROXY` point there. The proxy runs outside the sandbox. It tunnels HTTPS (`CONNECT`) and forwards plain HTTP for listed hosts, and answers `403` for the rest; it does not decrypt traffic. Tools that ignore the proxy variables get no network.

```text
command (sandbox)  ──HTTPS_PROXY──▶  proxy (host)  ──▶  listed host
                     macOS: Seatbelt allows only localhost:<proxy port>
                     Linux: own network namespace; a relay forwards 127.0.0.1:3128 to the proxy's unix socket
```

## Repository grants

A repository can ask for more access in `.rio/sandbox.json`:

```json
{"net": ["registry.npmjs.org"], "write": ["~/.npm"]}
```

The request grants nothing on its own. Until you approve it, each command's stderr says so. To review it:

```bash
cd ~/src/app && rio ext run sandbox-grant      # shows the request, asks y/N; -y to skip
```

This copies the request into `repos` in your `sandbox.json`, keyed by the workspace path. A grant applies to that directory and below, takes effect in new sessions, and only adds `write` paths and `net` hosts. If the repository edits its request later, the old grant stays as approved and commands report the new request as pending. Sandboxed commands cannot read or write Rio's config directory, so they cannot grant themselves access.

## Scope

- Only `/cmd` commands (and `/net` with `"net": "deny"`) are sandboxed. The model's `python` code is already limited to the workspace by Rio, and external MCP servers you configure run as you.
- The proxy filters by host name; it does not inject credentials.
- On Linux, unprivileged user namespaces must be allowed for `bwrap`.
