# rio

Rio runs coding agents with a minimal codemode harness: give the model Small
Python (core Python 3 language features and builtins only) and let it decide
everything else.

Rio has no model client and handles no tokens. It starts an agent CLI you already
use and are logged in to (Claude Code, Codex, Gemini CLI or Antigravity), in headless
mode, with its own harness. Rio replaces the system prompt where the CLI allows it,
turns off built-in tools where it can, and gives the model one tool over MCP:
`python`, served by `rio mcp`. Rio also speaks [ACP v1](https://agentclientprotocol.com/)
through `rio acp` for editor integration (Zed, JetBrains).

## Getting Started

Install via `uv`, and install and log in to at least one agent CLI:

```bash
uv tool install rio
```

## Usage

```bash
rio run "Fix gh issue 123."                      # Claude Code
rio run --agent codex "Fix gh issue 123."
rio run --agent gemini -m gemini-2.5-pro task.md
rio run --agent agy "Add tests for the parser."
```

A sole Markdown file argument is read as the task. The agent CLI prints its own
output; Rio exits with the CLI's exit code and prints the run directory, which
keeps the full output of every codemode call.

The `python` tool runs each call in a fresh [Small Python](https://pypi.org/project/small-python/)
runtime (`std=False`, core Python 3 language features and builtins only — zero
custom globals and no stdlib imports). `open()` reaches the working directory, a
per-call `/tmp`, and Rio's virtual `/rio/` namespace for progressive disclosure
`/rio/fs/` for directory listings, `/rio/cmd/` for asynchronous command requests,
`/rio/mcp/` for MCP discovery and `r+` tool calls, `/rio/skills/` for local and
remote skills, `/rio/inbox/` for human steering, peer-agent steering, and live
MCP server notifications, and `/rio/docs/` for built-in Rio documentation). Calls run with a model-chosen
timeout (default 120 seconds, at most a day); long output shows its head and tail
with the path of the full output. Rio implements the official MCP extensions for
OAuth Client Credentials (`ext-auth`, including `private_key_jwt`), asynchronous
Tasks (`io.modelcontextprotocol/tasks`), and Agent Skills
(`io.modelcontextprotocol/skills`).

Use `rio mcp` from any MCP client:

```json
{"mcpServers": {"rio": {"command": "rio", "args": ["mcp", "--cwd", "/path/to/project"]}}}
```

Or connect an ACP v1 editor client (such as Zed or JetBrains) to `rio acp`:

```json
{"agent_servers": {"Rio": {"command": "/path/to/rio", "args": ["acp"]}}}
```

## Documentation

Read the full documentation at [soasme.github.io/rio](https://soasme.github.io/rio/)
or browse the Markdown sources in [docs/](docs/README.md).

## Development

```bash
uv run pytest
uv run ruff check .
uv run mypy
uv run tanny check src/rio/tools.py specs
```

[`specs/`](specs) models runs, Small Python codemode calls, the MCP server/client,
and the ACP server with [Temporal Typing](https://pypi.org/project/temporal-typing/);
Tanny model-checks them and the contracts in `src/rio/tools.py`.

To run the Lean 4 verification, install [elan](https://github.com/leanprover/elan)
and build the pinned toolchain from the repository root:

```bash
cd tests/lean && lake build
```

See [the Lean behavior models](tests/lean/README.md) for their scope and limits.

* [rio.tools](src/rio/tools.py) runs the Small Python codemode tool.
* [rio.cmd](src/rio/cmd.py) runs asynchronous `/rio/cmd/<id>` command jobs with filtered environments.
* [rio.shellenv](src/rio/shellenv.py) filters host secrets out of `/rio/cmd/` subprocess environments (`~/.rio/config.json`).
* [rio.hooks](src/rio/hooks.py) runs user-configured `pre_cmd` / `post_cmd` / `pre_mcp` / `post_mcp` hooks (`~/.rio/config.json`).
* [rio.snapshots](src/rio/snapshots.py) stores git-safe out-of-repo workspace snapshots with conflict-checked rollback (`rio snapshot`).
* [rio.inbox](src/rio/inbox.py) implements human steering, peer-agent steering, and live MCP server notifications (`/rio/inbox/`, `rio steer`).
* [rio.extensions](src/rio/extensions/__init__.py) provides Rio's stable Extension API (v1) for custom workflows, tools, `/rio/` VFS namespaces, and lifecycle hooks (`rio ext`).
* [rio.vfs](src/rio/vfs.py) backs `open("/rio/...")` progressive disclosure, async commands, and MCP RPC.
* [rio.mcp](src/rio/mcp.py) serves codemode, MCP Tasks, and MCP Skills over stdio MCP.
* [rio.mcp_client](src/rio/mcp_client.py) connects external stdio and Streamable HTTP MCP servers.
* [rio.mcp_oauth](src/rio/mcp_oauth.py) implements MCP OAuth Client Credentials (including `private_key_jwt`).
* [rio.mcp_tasks](src/rio/mcp_tasks.py) implements the MCP Tasks extension (`io.modelcontextprotocol/tasks`).
* [rio.mcp_skills](src/rio/mcp_skills.py) implements the MCP Skills extension (`io.modelcontextprotocol/skills`).
* [rio.acp](src/rio/acp.py) serves Agent Client Protocol v1 over stdio JSON-RPC.
* [rio.agents](src/rio/agents.py) builds the headless command for each agent CLI.
* [rio.cli](src/rio/cli/README.md) runs tasks, serves MCP, and serves ACP.
