# Architecture

Rio follows [Freehand](https://microsoft.github.io/FreeHand/): give a frontier model
a short runtime description and one shell tool, and leave the decisions to it.
Rio does not call models itself. Each agent CLI keeps its own harness, login and
model client; Rio only shapes what the model sees and provides the tool.

```mermaid
flowchart LR
    R[rio run] -->|headless argv, prompt, MCP config| A[Agent CLI]
    A -->|tools/call bash| M[rio mcp]
    M -->|process group, timeout| S[bash]
    M -->|full output| O[run dir/out]
```

## Modules

| Module | Job |
| --- | --- |
| `rio.tools` | Run one bash command: model-chosen timeout, process-group kill, bounded output. |
| `rio.mcp` | Serve `bash` over stdio MCP (newline-delimited JSON-RPC). |
| `rio.agents` | Build the headless command, environment, and config files for each CLI. |
| `rio.cli` | `rio run`, `rio mcp`, `rio version`. |

## Per agent

| Agent | Headless | Prompt | Built-in tools | Rio's tool |
| --- | --- | --- | --- | --- |
| `claude` | `-p` | `--system-prompt` | off (`--tools ""`) | `--mcp-config`, `--strict-mcp-config`, `--allowedTools mcp__rio__bash` |
| `codex` | `exec`, approvals and sandbox bypassed | `developer_instructions` | shell off (`features.shell_tool`, `features.unified_exec`) | `-c mcp_servers.rio.*` |
| `gemini` | `--prompt`, `--yolo`, `--skip-trust` | `GEMINI_SYSTEM_MD` | excluded in settings | settings file via `GEMINI_CLI_SYSTEM_SETTINGS_PATH` |
| `agy` | `-p`, `--dangerously-skip-permissions` | prepended to the task | kept | `.agents/mcp_config.json` in the workspace |

For `claude`, `codex`, and `gemini`, Rio raises the CLI's MCP tool timeout to one
day so the model's `timeout_s` decides; `agy` runs with `--print-timeout 0s`.

For `agy`, Rio writes `.agents/mcp_config.json` for the run and restores the
previous file (or removes its own) when the CLI exits. Gemini's system settings
file replaces any admin system settings for that run.

## Runs

Each run gets `~/.rio/runs/RUN_ID/`. `out/` holds the full output of each bash
call, numbered in call order; generated settings and prompt files sit beside it.
Conversation history, resume and usage belong to the agent CLI.

## Safety

Rio has no sandbox and turns off approval prompts. Commands run with your
permissions. Run Rio in a container or VM for code you do not trust.
