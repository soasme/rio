<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-header-dark.svg">
    <img src="docs/assets/readme-header-light.svg" alt="rio — One python tool. Everything is a file." width="640">
  </picture>
</p>

<p align="center">
  <a href="https://soasme.github.io/rio/"><img alt="Docs" src="https://img.shields.io/badge/docs-soasme.github.io/rio-0e7490?style=for-the-badge&labelColor=141413"></a>
  <a href="https://pypi.org/project/rio/"><img alt="PyPI" src="https://img.shields.io/pypi/v/rio?style=for-the-badge&logo=pypi&logoColor=white&labelColor=141413&color=0891b2"></a>
  <a href="https://github.com/soasme/rio/actions/workflows/tests.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/soasme/rio/tests.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&labelColor=141413&label=tests"></a>
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/python-3.12+-2563eb?style=for-the-badge&logo=python&logoColor=white&labelColor=141413"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-475569?style=for-the-badge&labelColor=141413"></a>
</p>

**A minimal Plan 9 codemode harness for the coding agents you already use.**

Rio launches Claude Code, Codex CLI, Gemini CLI, or Antigravity as a bare loop — no model client, no API keys, and no suite of 20+ preset tools. It gives the model ~200 words of runtime description and one MCP tool: `python`, backed by [Small Python](https://pypi.org/project/small-python/) (core Python 3 and builtins only) over a Plan 9 [Open Agent File System (OAFS v1)](docs/oafs.md) mounted at `/`.

[Install](#install) · [Quick start](#quick-start) · [The idea](#the-idea) · [OAFS v1](#open-agent-file-system-oafs-v1) · [Agents](#supported-agents) · [Plugins](#plugins) · [Security](#security) · [Verification](#formal-verification) · [Docs](https://soasme.github.io/rio/) · [Changelog](CHANGELOG.md)

> Pre-1.0. APIs and configuration can change between minor releases.
> By default, `/cmd` runs commands with your user permissions. For untrusted repositories or tighter boundaries, enable [`rio-sandbox`](packages/rio-sandbox/README.md) (OS sandboxing via Seatbelt on macOS and bubblewrap on Linux) and read [Security](#security).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/readme-overview-dark.svg">
    <img src="docs/assets/readme-overview-light.svg" alt="Rio architecture: Claude Code, Codex CLI, Gemini CLI, and Antigravity connect over MCP to Rio's single Small Python tool, which accesses workspace files and Plan 9 OAFS v1 (/cmd, /net, /mnt, /dev, /env, /tmp) through open()." width="880">
  </picture>
</p>

## Install

Requires Python 3.12+ and at least one logged-in agent CLI (`claude`, `codex`, `gemini`, or `agy`):

```bash
uv tool install rio
```

Install optional first-party plugins alongside `rio`:

```bash
uv tool install rio --with rio-web --with rio-sandbox --with rio-subagents --with rio-memory
```

## Quick start

### Terminal

```bash
cd your-project
rio run "Fix gh issue 123."                            # Claude Code (default)
rio run -a codex -m gpt-5.4 -t high "Fix gh issue 123."
rio run -a gemini -m gemini-2.5-pro task.md            # reads a sole .md file as the task
rio run -a agy "Add tests for the parser."
```

Resume, verify, steer, and snapshot runs from the same CLI:

```bash
rio run --verify "pytest -q" "Fix the parser bug."     # re-prompts the agent until checks pass
rio run --resume <RUN_ID> "Now update the docs."       # continue an earlier claude/codex run
rio steer "Skip the migration, only fix the parser."   # inject a live message into a running session
rio snapshot restore <SNAPSHOT_ID>                     # roll back a conflict-checked workspace snapshot
```

Rio exits with the agent CLI's exit code and stores every codemode call's full output under `~/.local/state/rio/runs/<RUN_ID>/`.

### Local web UI

Enable [`rio-web`](packages/rio-web/README.md) to start, stream, reply, steer, diff, and stop runs from a browser:

```bash
rio ext enable rio_web
rio ext run web                                        # prints http://127.0.0.1:8765/?t=...
```

`rio ext run` forwards `--cwd`, `--mcp-config`, `-e`, `-a`, `-m`, `-t`, and `--verify` as defaults to turns started from the page.

### Editors (ACP v1) and MCP clients

Connect from Zed, JetBrains, or any [ACP v1](https://agentclientprotocol.com/) editor:

```json
{"agent_servers": {"Rio": {"command": "/path/to/rio", "args": ["acp"]}}}
```

Or expose Rio's `python` tool, `ext-tasks`, and `ext-skills` to any MCP client:

```json
{"mcpServers": {"rio": {"command": "rio", "args": ["mcp", "--cwd", "/path/to/project"]}}}
```

## The idea

Most agent harnesses rebuild the LLM client, ship dozens of overlapping tools, and inject long workflow scripts before the model sees the task. Rio keeps the model-facing surface small and pushes structure into a single uniform interface:

1. **Reuse your agent CLI.** Claude Code, Codex, Gemini CLI, and Antigravity already manage auth, streaming, and retries. Rio strips overlapping built-in tools where the CLI allows it and leaves only `python`.
2. **One tool, one boundary.** Every `python` call runs in a fresh [Small Python](https://pypi.org/project/small-python/) interpreter (`std=False`, zero custom globals). All effects — files, commands, sockets, MCP servers, skills, and plugins — go through `open()` on a Plan 9 filesystem, where hooks, policies, and timeouts run.

| Concern | Typical harness | Rio |
| --- | --- | --- |
| **Model & auth** | Custom LLM client + API keys | Reuses the agent CLI you already installed and logged in to |
| **System prompt** | Thousands of tokens of workflow rules | ~200-word runtime description (81-word prompt + 123-word tool spec) |
| **Tool surface** | 20+ preset tools + eager MCP schemas | One `python` tool + lazy `/mnt/mcp/` discovery |
| **Host interface** | Ad-hoc tool APIs and raw shell | Plan 9 OAFS v1 at `/`: everything is a file behind `open()` |
| **Long-running work** | Fixed timeouts and polling loops | Model-chosen `timeout_s` (up to 24h) + `/cmd` `notify` into `/mnt/inbox` |
| **Isolation & policy** | Host shell or container-only | Secret-filtered `/env` & `/cmd`, pluggable `ExecutionBackend`, optional `rio-sandbox` |
| **Correctness** | Unit tests | Unit tests + 54 Temporal Typing models (`tanny`) + 137 Lean 4 theorems |

## Open Agent File System (OAFS v1)

Three Plan 9 rules cover the entire runtime:

1. **Everything is a file.** `open()` reaches the workspace, an ephemeral per-call `/tmp`, and the tree below.
2. **Reading a directory lists it:** one entry per line, with `/` after subdirectories.
3. **A write is one message:** reading the same open file returns the reply.

```text
/
├── dev/   cons(3): null pid random sysname time user
├── env/   env(3): one file per variable, secrets filtered
├── cmd/   Inferno cmd(3): clone, n/{ctl,data,stderr,wait,status}
├── net/   ip(3), ndb(8): cs dns tcp/ udp/
├── mnt/   mcp/ skills/ inbox scratch/ ext/ + plugin mounts
└── tmp/   per-call scratch (deleted on exit)
```

Inside a `python` call, the model orchestrates files, commands, and MCP services using core Python 3, builtins, and small `json`, `os`, `os.path`, and `sys` modules; when full Python 3 or other stdlib is needed, it writes a script to `/mnt/scratch/` and runs `python3 "$RIO_SCRATCH/..."` through `/cmd`:

```python
# Read and edit workspace files with Python builtins
src = open("calculator.py").read()
open("calculator.py", "w").write(src.replace("return a // b", "return a / b"))

# Run a host command through Inferno cmd(3)
f = open("/cmd/clone", "r+")
f.write("exec pytest -q")
n = f.read().strip()
print(open(f"/cmd/{n}/wait").read(), open(f"/cmd/{n}/data").read())

# Use full Python 3 / stdlib without leaving files in the workspace
open("/mnt/scratch/check.py", "w").write("import json\nprint(json.dumps({'ok': True}))\n")
f = open("/cmd/clone", "r+")
f.write('exec python3 "$RIO_SCRATCH/check.py"')
n = f.read().strip()
print(open(f"/cmd/{n}/wait").read(), open(f"/cmd/{n}/data").read())
```

See [docs/oafs.md](docs/oafs.md) for the full specification and [docs/codemode.md](docs/codemode.md) for timeouts, truncation, and cancellation.

## Supported agents

| Agent | Flag | System prompt | Built-in tools | Thinking (`-t`) |
| --- | --- | --- | --- | --- |
| **Claude Code** | `-a claude` (default) | `--system-prompt` | Disabled (`--tools ""`) | `low`, `medium`, `high`, `xhigh`, `max` |
| **Codex CLI** | `-a codex` | `-c developer_instructions=...` | Shell disabled | `low`, `medium`, `high`, `xhigh` |
| **Gemini CLI** | `-a gemini` | `GEMINI_SYSTEM_MD` | Excluded via `tools.exclude` | — |
| **Antigravity** | `-a agy` | Prepended to task | Kept (no disable flag) | `low`, `medium`, `high`, `xhigh`, `max` |

All launch files staged for Gemini or Antigravity are snapshotted before startup and restored on exit or interrupt. Details in [docs/agents.md](docs/agents.md).

## Plugins

Rio's core stays small. Optional capabilities ship as [Extensions API v1](docs/extensions.md) plugins:

| Package | Distribution | What it does |
| --- | --- | --- |
| [`rio-web`](packages/rio-web/README.md) | PyPI | Local web UI for starting, streaming, replying, steering, diffing, and stopping runs |
| [`rio-sandbox`](packages/rio-sandbox/README.md) | PyPI | OS sandbox for `/cmd` (Seatbelt on macOS, bubblewrap on Linux) with host-filtering proxy, repo grants, and secret injection |
| [`rio-subagents`](packages/rio-subagents/README.md) | PyPI | Parallel subagents launched from codemode via `/mnt/agents`, reporting completions into `/mnt/inbox` |
| [`rio-memory`](packages/rio-memory/README.md) | PyPI | Project notes and prior session recall carried across runs via `/mnt/memory` |
| [`rio-waste-check`](packages/rio-waste-check/README.md) | Workspace | Records each run's calls and flags repeated work, unchanged rereads, error streaks, and failing commands |

Enable any installed plugin permanently with `rio ext enable <module>` or per run with `rio run -e <module> ...`.

## Security

- **Repository files are untrusted.** Rio loads `<cwd>/.mcp.json` (replaced by `--mcp-config PATH` when given), but never auto-loads repo hooks or repo extensions. An MCP server config can run commands, so use a container or VM for untrusted checkouts.
- **Single secret filter.** `/env` and `/cmd` share one `env_policy` filter that strips secret-like variables by default.
- **Policy-gated networking.** `/net` blocks cloud metadata and link-local ranges, binds `announce` to loopback, and enforces `net_policy` allow/deny lists.
- **Optional OS sandboxing.** [`rio-sandbox`](packages/rio-sandbox/README.md) runs `/cmd` fail-closed inside Seatbelt or bubblewrap, restricts writes and secret paths (`~/.ssh`, `~/.aws`, keychains, Rio config), filters outbound hosts through a host-side proxy, and injects HTTPS secrets without exposing their values to the sandbox.
- **Pluggable backends.** Extensions can register an `ExecutionBackend` (`rio.register_backend()`) to route workspace files, `/cmd`, `/net`, and `/env` into a container, micro-VM, or remote host.
- **Hardened local web UI.** [`rio-web`](packages/rio-web/README.md) binds `127.0.0.1` only, checks loopback `Host` and `Origin`, requires a per-launch `HttpOnly` cookie + `X-Rio-Token` header on mutations, and serves a nonce-gated CSP.

See [docs/settings.md](docs/settings.md) and [docs/architecture.md](docs/architecture.md) for the full security model.

## Formal verification

Rio checks its runtime contracts, protocol state machines, and plugin policies with two formal layers in CI alongside unit tests:

- **54 [Temporal Typing](https://temporal-typing.julin.ai/) models** verified exhaustively by [Tanny](https://tanny.julin.ai/) across Python runtime contracts, OAFS VFS, MCP/ACP servers, hooks, snapshots, steering, watchdog, `--verify`, `rio-sandbox` proxy/secrets, `rio-subagents` lifecycle, `rio-web` auth/turns (including TypeScript `turn.ts`), `rio-memory`, and `rio-waste-check`.
- **137 Lean 4 theorems** in `tests/lean/` (`RioAgent.lean`, `RioCli.lean`, `RioEvals.lean`) covering MCP routing, VFS write gating, secret isolation, sandbox policies, CLI exit codes, and evaluation grading integrity.

See [docs/verification.md](docs/verification.md) for the full list of verified properties and scope limits.

## Documentation

Full documentation site: [soasme.github.io/rio](https://soasme.github.io/rio/)

| Guide | Topic |
| --- | --- |
| [Quick Start](docs/quickstart.md) | Install, first task, external MCP servers, and ACP editor setup |
| [Open Agent File System (OAFS v1)](docs/oafs.md) | Plan 9 agent filesystem specification and conformance checklist |
| [Small Python Codemode](docs/codemode.md) | `python` MCP tool, sandbox boundaries, timeouts, and output truncation |
| [Extensions API (v1)](docs/extensions.md) | Lifecycle hooks, custom tools, `/mnt/<ns>/` mounts, workflow commands, and flags |
| [Skills](docs/skills.md) | Agent Skills (`SKILL.md`), local discovery, remote `ext-skills` SHA-256 verification |
| [Steering & Event Inbox](docs/steering.md) | Human steering (`rio steer`), peer-agent steering, and live MCP notifications |
| [MCP & Extensions](docs/mcp.md) | `ext-auth` (OAuth Client Credentials), `ext-tasks`, `ext-skills`, and subscriptions |
| [ACP v1 (Editors)](docs/acp.md) | Editor integration, agent/model/thinking selection, and per-session `mcpServers` |
| [Python SDK](docs/sdk.md) | Embedding Rio's runtime, OAFS VFS, extensions, and servers in Python |
| [CLI Reference](docs/cli.md) | All commands, flags, exit codes, and environment variables |
| [Settings](docs/settings.md) | `~/.config/rio/config.json`, `~/.config/rio/mcp.json`, `env_policy`, `net_policy`, hooks, snapshots |
| [Agent CLIs](docs/agents.md) | Claude Code, Codex, Gemini CLI, and Antigravity headless wiring |
| [Architecture](docs/architecture.md) | Module boundaries, data flow, run directories, and safety model |
| [Formal Verification](docs/verification.md) | Temporal Typing (Tanny) models and Lean 4 behavior proofs |

Runnable examples live in [examples/extensions/](examples/extensions/) and [examples/sdk/](examples/sdk/).

## Development

```bash
git clone https://github.com/soasme/rio.git && cd rio
uv sync --locked --dev
make check
```

`make check` runs `ruff check`, `ruff format --check`, `ty check`, `pytest`, `pnpm check` (`packages/rio-web/ui`), `tanny check` across core and plugin specs, `make build-docs`, and `lake build` in `tests/lean`.

## License

MIT. See [LICENSE](LICENSE).
