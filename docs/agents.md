# Agent CLIs

Rio does not bundle an LLM HTTP client or manage model credentials. Instead, it launches an installed agent CLI in headless mode, replaces its system prompt where supported, disables overlapping built-in tools where possible, and connects it to `rio mcp` for the single `python` codemode tool.

## Supported CLIs

| Agent | Flag | Headless invocation | System prompt | Thinking / effort | JSON stream (`--format json`) | Built-in tools | Rio MCP wiring |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Claude Code | `--agent claude` (default) | `claude -p <task>` | `--system-prompt` | `--effort low\|medium\|high\|xhigh\|max` | `--output-format stream-json --verbose` | Disabled (`--tools ""`) | `--mcp-config`, `--strict-mcp-config`, `--allowedTools mcp__rio__python[,mcp__rio__<direct_tool>...]` |
| Codex CLI | `--agent codex` | `codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox -C <cwd> -- <task>` | `-c developer_instructions=...` | `-c model_reasoning_effort=low\|medium\|high\|xhigh` | `--json` | Shell disabled (`features.shell_tool=false`, `features.unified_exec=false`) | `-c mcp_servers.rio.command=...`, `-c mcp_servers.rio.args=...` |
| Gemini CLI | `--agent gemini` | `gemini --yolo --skip-trust --prompt=<task>` | `GEMINI_SYSTEM_MD` file in run dir | — | `--output-format stream-json` | Excluded in `tools.exclude` | `GEMINI_CLI_SYSTEM_SETTINGS_PATH` file in run dir |
| Antigravity | `--agent agy` | `agy -p <prompt+task> --dangerously-skip-permissions --print-timeout 0s` | Prepended to task text | `--effort low\|medium\|high\|xhigh\|max` | `--output-format stream-json` | Kept (no CLI flag to disable) | Workspace `.agents/mcp_config.json` |

## The System Prompt

Rio sends a minimal Plan 9-style [OAFS v1](oafs.md) system prompt telling the model how the runtime behaves without prescribing harness-specific rules or workflows:

- Use the `python` tool from the `rio` MCP server.
- Write code using only core Python 3 language features and builtins (plus small `json`, `os`, `os.path`, and `sys` modules).
- The `python` tool description carries the rules: everything is a file as in Plan 9, reading a directory lists it, a write is one message whose reply is read back.
- When external MCP servers are configured, their names are noted under `/mnt/mcp/`.
- Reply without calling a tool to end the task.
- Extensions may append sections or override the system prompt in `before_run`.

## Desktop `PATH` Fallback

When launched from GUI editors (macOS Finder/Dock) with a minimal `PATH`, `rio.agents.resolve_launch()` appends existing standard install directories after the caller's explicit `PATH` (never shadowing user-chosen binaries):

1. `Path(sys.executable).parent`
2. `~/.local/bin`, `~/.npm-global/bin`, `~/.bun/bin`, `~/.volta/bin`, `~/.cargo/bin`, latest `~/.nvm/versions/node/*/bin`
3. `/opt/homebrew/bin`, `/opt/homebrew/sbin`, `/usr/local/bin`

## Tool Timeouts

Because Small Python codemode lets the model pick `timeout_s` per call (up to 86,400 seconds / one day), Rio raises each CLI's MCP transport timeout so the CLI does not cut off a call prematurely:

- **Claude Code**: `MCP_TOOL_TIMEOUT=86400000`
- **Codex CLI**: `-c mcp_servers.rio.tool_timeout_sec=86400`
- **Gemini CLI**: `"timeout": 86400000` in the generated MCP server entry
- **Antigravity**: `--print-timeout 0s`

## Launch File Restoration

Some CLIs require configuration files on disk before startup (`gemini-settings.json` and `system.md` in the run directory for Gemini; `.agents/mcp_config.json` in the workspace for Antigravity). `rio.cli.launch` snapshots every target path before writing and restores the previous bytes — or removes newly created files and empty parent directories — in a `finally` block on normal exit, nonzero exit, or `KeyboardInterrupt`.

This invariant is model-checked in `specs/agent_run.py` (`file_restored` and `rio_file_only_while_working`).
