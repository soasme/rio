# Run your first task

This tutorial walks through installing Rio, running a task with Small Python codemode, connecting an external MCP server, and wiring Rio into an ACP editor.

## Install Rio

```bash
uv tool install rio
```

## Install an agent CLI

Rio runs an agent CLI you already use. Install one and log in with it, for example Claude Code or Codex:

```bash
npm install -g @anthropic-ai/claude-code
claude
```

## Run a task

Change to the project Rio should work in and describe the outcome:

```bash
cd my-project
rio run "Fix the rounding bug in calculator.py."
```

The agent CLI prints its progress while calling Rio's `python` codemode tool (`small-python`, core Python 3 + builtins + small `json`, `os`, `sys` modules). When it finishes, Rio prints the run directory (`~/.local/state/rio/runs/<RUN_ID>/`), which keeps the full output of every codemode call.

Pick another agent CLI with `--agent codex`, `--agent gemini`, or `--agent agy`, and optionally pass `-m MODEL`.

## Run a task from a Markdown file

For a longer request, write the instructions in a Markdown file:

```markdown
# Task

Fix calculator.divide so it returns the exact quotient.
Only modify calculator.py.
```

Then pass the file directly to `rio run`:

```bash
rio run task.md
```

When given a single existing `.md` file path, Rio reads its contents as the task text. If you pass additional words (for example `rio run "Follow task.md and double-check edge cases."`), Rio sends the joined arguments as the task text.

## Connect an external MCP server

To expose external tools or skills inside Small Python codemode, add `~/.config/rio/mcp.json` (`<cwd>/.mcp.json` is also loaded):

```json
{
  "mcpServers": {
    "docs": {
      "url": "https://mcp.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${DOCS_TOKEN}"
      }
    }
  }
}
```

Rio notes the configured server names under `/mnt/mcp/` in its system prompt; codemode can then discover tools lazily via `open("/mnt/mcp/docs/").read()`, inspect a tool schema with `open("/mnt/mcp/docs/search").read()`, call it via `open("/mnt/mcp/docs/search", "r+")`, and read skills from `open("/mnt/skills/").read()`.

## Use Rio from Zed or JetBrains (ACP)

Point your editor's ACP external agent configuration at `rio acp`:

```json
{
  "agent_servers": {
    "Rio": {
      "command": "/absolute/path/to/rio",
      "args": ["acp", "--agent", "claude"]
    }
  }
}
```

See [ACP v1 (Editors)](acp.md) for full editor configuration and per-session MCP server support.
