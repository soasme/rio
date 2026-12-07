# Architecture

Rio follows [Freehand](https://microsoft.github.io/FreeHand/) using codemode instead
of bash: give a frontier model a lean runtime description and one Small Python tool
(`python`), and leave the decisions to it. Rio does not call models itself. Each
agent CLI keeps its own harness, login and model client; Rio only shapes what the
model sees and provides the tool.

```mermaid
flowchart LR
    E[Editor / ACP Client] -->|ACP v1 JSON-RPC| P[rio acp]
    P --> A[Agent CLI]
    R[rio run] -->|headless argv, prompt, MCP config| A
    A -->|tools/call python| M[rio mcp]
    M -->|std=False, cwd + /tmp mounts| S[Small Python]
    S -->|mcp_tools / mcp_call| X[External MCP servers]
    M -->|full output| O[run dir/out]
```

## Modules

| Module | Job |
| --- | --- |
| `rio.tools` | Run one Small Python codemode call: `std=False` (builtins only), mounted `cwd` and `/tmp`, model-chosen timeout, bounded output. |
| `rio.mcp` | Serve `python` over stdio MCP (newline-delimited JSON-RPC 2.0). |
| `rio.mcp_client` | Connect external stdio and Streamable HTTP MCP servers into codemode (`mcp_tools`, `mcp_call`). |
| `rio.acp` | Expose Rio over Agent Client Protocol v1 (`initialize`, `session/new`, `session/prompt`, `session/cancel`, `session/update`, per-session `mcpServers`). |
| `rio.agents` | Build the headless command, lean system prompt, environment, and config files for each CLI. |
| `rio.cli` | `rio run`, `rio mcp`, `rio acp`, `rio version`. |

## Per agent

| Agent | Headless | Prompt | Built-in tools | Rio's tool |
| --- | --- | --- | --- | --- |
| `claude` | `-p` | `--system-prompt` | off (`--tools ""`) | `--mcp-config`, `--strict-mcp-config`, `--allowedTools mcp__rio__python` |
| `codex` | `exec`, approvals and sandbox bypassed | `developer_instructions` | shell off (`features.shell_tool`, `features.unified_exec`) | `-c mcp_servers.rio.*` |
| `gemini` | `--prompt`, `--yolo`, `--skip-trust` | `GEMINI_SYSTEM_MD` | excluded in settings | settings file via `GEMINI_CLI_SYSTEM_SETTINGS_PATH` |
| `agy` | `-p`, `--dangerously-skip-permissions` | prepended to the task | kept | `.agents/mcp_config.json` in the workspace |

For `claude`, `codex`, and `gemini`, Rio raises the CLI's MCP tool timeout to one
day so the model's `timeout_s` decides; `agy` runs with `--print-timeout 0s`.

For `agy`, Rio writes `.agents/mcp_config.json` for the run and restores the
previous file (or removes its own) when the CLI exits. Gemini's system settings
file replaces any admin system settings for that run.

## External MCP servers

External MCP servers are configured in `~/.rio/mcp.json` and `<cwd>/.mcp.json` using
the standard `mcpServers` object (project entries override global entries by name;
`${VAR}` expands from the environment). Over `rio acp`, clients may also supply
per-session stdio or Streamable HTTP servers in `session/new` (`mcpServers`); their
environment values and HTTP headers stay literal and cannot collide with configured
server names. Connections open lazily on first `mcp_tools()` / `mcp_call()` and
close when `rio mcp` exits.

## Runs

Each run or ACP session gets `~/.rio/runs/RUN_ID/`. `out/` holds the full output of
each codemode call, numbered in call order; generated settings and prompt files sit
beside it. Private ACP session MCP configs (`0600`) are removed when the ACP server
closes. Conversation history, resume and usage belong to the agent CLI.

## Safety

Small Python runs each call in its own worker process with `std=False` and mounts
only `cwd` and a fresh per-call `/tmp` (no shell/bash tool). However, approvals are
turned off on the agent CLI, codemode can write files inside `cwd`, and configured
external stdio MCP servers run with your user permissions. Use a container or VM for
untrusted repositories or untrusted MCP servers.
