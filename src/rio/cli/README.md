# rio.cli

`rio.cli` is the command-line application.

```bash
rio run --agent claude "Fix the failing tests."
rio mcp --cwd . --out /tmp/rio-out
rio version
```

`rio run` builds a `Launch` with `rio.agents`, writes its files, runs the agent CLI
with inherited stdio, and restores the files afterwards (`launch`). `rio mcp` serves
`rio.mcp` on stdin and stdout.

## Modules

| Module | Responsibility |
| --- | --- |
| [__init__.py](__init__.py) | Parse commands, resolve task text or Markdown files, launch agent CLIs, serve MCP. |
| [status.py](status.py) | Report terminal program status through OSC 7501. |

See the [CLI reference](../../../docs/reference/cli.md) for all commands and options.
