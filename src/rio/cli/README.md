# rio.cli

`rio.cli` is the command-line application.

```bash
rio run --agent claude "Fix the failing tests."
rio mcp --cwd . --out /tmp/rio-out
rio acp --agent codex
rio ext list
rio snapshot list
rio steer "Focus on tests first."
rio version
```

`rio run` builds a `Launch` with `rio.agents`, stages its files safely, runs the agent CLI
with inherited stdio, and restores the files afterwards (`launch`). `rio mcp` serves
`rio.mcp` (Small Python codemode) on stdin and stdout. `rio acp` serves `rio.acp`
(Agent Client Protocol v1) on stdin and stdout. `rio ext`, `rio snapshot`, and `rio steer`
manage extensions, workspace snapshots, and live steering events.

## Modules

| Module | Responsibility |
| --- | --- |
| [__init__.py](__init__.py) | Parse commands, resolve task text or Markdown files, launch agent CLIs, serve MCP/ACP, and manage extensions, snapshots, and steering. |
| [status.py](status.py) | Report terminal program status through OSC 7501. |

See the [CLI reference](../../../docs/reference/cli.md) for all commands and options.
