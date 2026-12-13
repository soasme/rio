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

A sole Markdown file argument is read as the task. Rio exits with the CLI's exit code and prints the run directory (`~/.local/state/rio/runs/<RUN_ID>/`), which stores the full output of every codemode call.

## Modes

| Mode | Command | Use |
| --- | --- | --- |
| **Headless CLI** | `rio run` | Run Claude Code, Codex, Gemini CLI, or Antigravity with a short prompt and `rio mcp`. |
| **MCP Server** | `rio mcp` | Serve `python`, `ext-tasks`, and `ext-skills` over stdio JSON-RPC for any MCP client. |
| **ACP v1 (Editors)** | `rio acp` | Connect Zed, JetBrains, or any [ACP v1](https://agentclientprotocol.com/) client with model/agent/thinking selection and per-session `mcpServers`. |
| **Extensions** | `rio ext` | Load and run Python extensions with lifecycle hooks, custom `/mnt/<ns>/` mounts, tools, and workflow commands. |
| **Steering & Snapshots** | `rio steer` / `rio snapshot` | Steer active runs live and capture conflict-checked workspace snapshots. |

Connect from any MCP client:

```json
{"mcpServers": {"rio": {"command": "rio", "args": ["mcp", "--cwd", "/path/to/project"]}}}
```

Connect from an ACP v1 editor (Zed, JetBrains):

```json
{"agent_servers": {"Rio": {"command": "/path/to/rio", "args": ["acp"]}}}
```

## Plan 9 Open Agent File System (OAFS v1)

Every `python` call runs in a fresh Small Python worker: core language and builtins, no imports. Everything is a file, as in Plan 9; reading a directory lists it; a write is one message whose reply is read from the same open file.

```text
/
├── dev/   cons(3): null pid random sysname time user
├── env/   env(3): one file per variable, secrets filtered
├── cmd/   Inferno cmd(3): clone, n/{ctl,data,stderr,wait,status}
├── net/   ip(3), ndb(8): cs dns tcp/ udp/
├── mnt/   mcp/ skills/ inbox, extension mounts
└── tmp/   per-call scratch
```

## Documentation

Full site at [soasme.github.io/rio](https://soasme.github.io/rio/):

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
| [Settings](docs/settings.md) | `~/.config/rio/config.json`, `~/.config/rio/mcp.json`, `env_policy`, `net_policy`, hooks, and snapshots |
| [Agent CLIs](docs/agents.md) | Claude Code, Codex, Gemini CLI, and Antigravity headless wiring |
| [Architecture](docs/architecture.md) | Module boundaries, data flow, run directories, and safety model |
| [Formal Verification](docs/verification.md) | Temporal Typing (Tanny) models and Lean 4 behavior proofs |

See [examples/extensions/](examples/extensions/) and [examples/sdk/](examples/sdk/) for runnable examples.

## Plugins

| Package | What it does |
| --- | --- |
| [`rio-subagents`](packages/rio-subagents/README.md) | Starts parallel subagents from codemode through `/mnt/agents`; endings arrive in the inbox, so the model keeps working. |
| [`rio-memory`](packages/rio-memory/README.md) | Project notes and earlier sessions that carry across runs, through `/mnt/memory` and a short system prompt section. |
| [`rio-web`](packages/rio-web/README.md) | Chat with Rio in a local web page: start, stream, reply, steer, and stop runs. |
| [`rio-waste-check`](packages/rio-waste-check/README.md) | Record each run's calls and point out what it wasted: repeated work, rereads, error streaks, failing commands. |
| [`rio-sandbox`](packages/rio-sandbox/README.md) | Runs `/cmd` commands in an OS sandbox (Seatbelt on macOS, bubblewrap on Linux) with a user policy for writes, secret paths, and network. |

## Development

```bash
make check
```

Runs `ruff check`, `ruff format --check`, `ty check`, `pytest`, `tanny check src/rio/tools.py specs`, `make build-docs`, and `lake build` in `tests/lean`. See [docs/verification.md](docs/verification.md) and [tests/lean/README.md](tests/lean/README.md) for verification scope.

Module boundaries are in [docs/architecture.md](docs/architecture.md#modules).
