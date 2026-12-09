# rio

Rio runs coding agents with a minimal Plan 9 codemode harness: give the model [Small Python](https://pypi.org/project/small-python/) (core Python 3 language features and builtins only) plus a Plan 9-style [Open Agent File System (OAFS v1)](docs/oafs.md) mounted at `/`, and let it manage everything else.

Rio has no model client and handles no API keys. It launches an agent CLI you already use and are logged in to (Claude Code, Codex, Gemini CLI, or Antigravity) as a bare loop, disables overlapping built-in tools where possible, and serves one tool over MCP: `python`.

## Quick Start

Install via `uv`, and install and log in to at least one agent CLI:

```bash
uv tool install rio
```

Run a coding task headless:

```bash
rio run "Fix gh issue 123."                      # Claude Code (default)
rio run --agent codex "Fix gh issue 123."
rio run --agent gemini -m gemini-2.5-pro task.md
rio run --agent agy "Add tests for the parser."
```

A sole Markdown file argument is read as the task. Rio exits with the CLI's exit code and prints the run directory (`~/.rio/runs/<RUN_ID>/`), which stores the full output of every codemode call.

## Modes

| Mode | Command | Use |
| --- | --- | --- |
| **Headless CLI** | `rio run` | Run Claude Code, Codex, Gemini CLI, or Antigravity with a 4-line Plan 9 prompt and `rio mcp`. |
| **MCP Server** | `rio mcp` | Serve `python`, `ext-tasks`, and `ext-skills` over stdio JSON-RPC for any MCP client. |
| **ACP v1 (Editors)** | `rio acp` | Connect Zed, JetBrains, or any [ACP v1](https://agentclientprotocol.com/) client with model/agent/thinking selection and per-session `mcpServers`. |
| **Extensions** | `rio ext` | Load and run Python extensions with lifecycle hooks, custom `/mnt/<ns>/` mounts, tools, and workflow commands. |
| **Steering & Snapshots** | `rio steer` / `rio snapshot` | Steer active runs live via `/mnt/inbox/` and capture conflict-checked workspace snapshots. |

Connect from any MCP client:

```json
{"mcpServers": {"rio": {"command": "rio", "args": ["mcp", "--cwd", "/path/to/project"]}}}
```

Connect from an ACP v1 editor (Zed, JetBrains):

```json
{"agent_servers": {"Rio": {"command": "/path/to/rio", "args": ["acp"]}}}
```

## Plan 9 Open Agent File System (OAFS v1)

Every `python` call runs in a fresh Small Python worker (`std=False`, zero custom globals, no stdlib imports). Everything is a file via `open()`:

```text
/
├── fs/         workspace directory listings inside cwd (relative open() reads/writes files)
├── dev/        Plan 9 cons(3) devices: null (rw), time, random, pid, user, sysname, wd, osversion
├── env/        Plan 9 env(3) read-only secret-scrubbed session environment
├── cmd/        async commands: /cmd (submit) -> /cmd/<id>/{status,output,wait,ctl}
├── proc/       Plan 9 proc(3) session processes: /proc/<pid>/{status,args,cwd,fd,output,wait,ctl,note,notepg}
├── net/        Plan 9 ip(3)/ndb(8) networking: /net/{cs,dns,tcp,udp,tls}
├── srv/        Plan 9 srv(3) service registry (/srv/oafs JSON capability manifest)
├── mnt/        mounted services: /mnt/mcp/, /mnt/skills/, /mnt/inbox/, /mnt/ext/, /mnt/<custom>/
├── doc/        bundled Markdown documentation (open("/doc/oafs").read())
└── tmp/        per-call ephemeral scratch directory
```

## Documentation

Full site at [soasme.github.io/rio](https://soasme.github.io/rio/) and bundled in-runtime at `/doc/`:

| Guide | Topic |
| --- | --- |
| [Quick Start](docs/quickstart.md) | Install, first task, external MCP servers, and ACP editor setup |
| [Open Agent File System (OAFS v1)](docs/oafs.md) | Tool-agnostic Plan 9 agent filesystem specification and conformance checklist |
| [Small Python Codemode](docs/codemode.md) | `python` MCP tool, sandbox boundaries, timeouts, and output truncation |
| [Extensions API (v1)](docs/extensions.md) | Lifecycle hooks, custom tools, custom `/mnt/<ns>/` mounts, workflow commands, and flags |
| [Skills](docs/skills.md) | Agent Skills (`SKILL.md`), local discovery, remote `ext-skills` SHA-256 verification |
| [Steering & Event Inbox](docs/steering.md) | Human steering (`rio steer`), peer-agent steering, and live MCP notifications |
| [MCP & Extensions](docs/mcp.md) | `ext-auth` (OAuth Client Credentials), `ext-tasks`, `ext-skills`, and event subscriptions |
| [ACP v1 (Editors)](docs/acp.md) | Editor integration, agent/model/thinking selection, and per-session `mcpServers` |
| [Python SDK](docs/sdk.md) | Embedding Rio's runtime, OAFS VFS, extensions, and servers in Python |
| [CLI Reference](docs/cli.md) | All commands, flags, exit codes, and environment variables |
| [Settings](docs/settings.md) | `~/.rio/config.json`, `~/.rio/mcp.json`, `env_policy`, `net_policy`, hooks, and snapshots |
| [Agent CLIs](docs/agents.md) | Claude Code, Codex, Gemini CLI, and Antigravity headless wiring |
| [Architecture](docs/architecture.md) | Module boundaries, data flow, run directories, and safety model |
| [Formal Verification](docs/verification.md) | 21 Temporal Typing (Tanny) models and Lean 4 behavior proofs |

See [examples/extensions/](examples/extensions/) and [examples/sdk/](examples/sdk/) for runnable examples.

## Development

```bash
make check
```

Runs `ruff check`, `ruff format --check`, `ty check`, `pytest`, `tanny check src/rio/tools.py specs`, `make build-docs`, and `lake build` in `tests/lean`. See [docs/verification.md](docs/verification.md) and [tests/lean/README.md](tests/lean/README.md) for verification scope.

### Modules

- [rio.tools](src/rio/tools.py) — Small Python codemode execution with `temporal_typing` fallback stub.
- [rio.vfs](src/rio/vfs.py) — Plan 9-style [Open Agent File System (OAFS v1)](docs/oafs.md) mounted at `/`.
- [rio.cmd](src/rio/cmd.py) — Asynchronous `/cmd/<id>` jobs and Plan 9 `/proc/` process control.
- [rio.net](src/rio/net.py) — Plan 9 `/net/` networking (`tcp`, `udp`, `tls`, `cs`, `dns`) with metadata SSRF protection.
- [rio.shellenv](src/rio/shellenv.py) — Secret filtering for `/env/` and `/cmd/` subprocesses.
- [rio.hooks](src/rio/hooks.py) — User-configured `pre_cmd` / `post_cmd` / `pre_mcp` / `post_mcp` hooks.
- [rio.snapshots](src/rio/snapshots.py) — Git-safe out-of-repo workspace snapshots with conflict-checked rollback.
- [rio.inbox](src/rio/inbox.py) — Human steering, peer-agent steering, and live MCP notifications (`/mnt/inbox/`).
- [rio.extensions](src/rio/extensions/__init__.py) — Stable Extension API (v1) for workflows, tools, `/mnt/` VFS mounts, and hooks.
- [rio.mcp](src/rio/mcp.py) — Stdio MCP server (`python`, `ext-tasks`, `ext-skills`).
- [rio.mcp_client](src/rio/mcp_client.py) — External stdio and Streamable HTTP MCP client.
- [rio.mcp_oauth](src/rio/mcp_oauth.py) — MCP OAuth Client Credentials (`client_secret_*`, `private_key_jwt`).
- [rio.mcp_tasks](src/rio/mcp_tasks.py) — MCP Tasks extension (`io.modelcontextprotocol/tasks`).
- [rio.mcp_skills](src/rio/mcp_skills.py) — MCP Skills extension (`io.modelcontextprotocol/skills`).
- [rio.acp](src/rio/acp.py) — Agent Client Protocol v1 server (`rio acp`).
- [rio.agents](src/rio/agents.py) — Headless launchers and lean Plan 9 prompt for each agent CLI.
- [rio.cli](src/rio/cli/README.md) — CLI entrypoint (`rio run`, `mcp`, `acp`, `ext`, `snapshot`, `steer`, `version`).
