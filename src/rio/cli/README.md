# rio.cli

`rio.cli` is the command-line application for coding tasks. It joins provider
configuration and the agent loop.

```bash
rio login anthropic
rio run --provider anthropic "Fix the failing tests."
rio run --resume SESSION_ID "Also update the changelog."
rio version
```

## Run and resume

[run.py](run.py) exposes `run_session(prompt, *, ...)`. Options are keyword
arguments: `cwd`, `provider_name`, `model`, `thinking_level`, `resume`,
`output_mode` and `agents_md`. It returns `(succeeded, session_id)`.

A new run resolves a catalog provider and creates a session directory under
`~/.rio/sessions/`. A resume keeps the saved directory, provider, model and
thinking level unless options override them; the task becomes a new message.

Human output prints each transcript item. JSON output prints one item per line
with `session_id`, then the final meta.

## Design principles

- **Thin by design.** The CLI parses arguments, wires `rio.coding` and
  `rio.agent` together, and renders items.
- **Nothing imports `rio.cli`.** It is the top of the dependency graph.

## Modules

| Module | Responsibility |
| --- | --- |
| [__init__.py](__init__.py) | Parse commands, resolve task text or Markdown files, dispatch handlers and set exit status. |
| [run.py](run.py) | Create or resume sessions, construct providers and publish items. |
| [render.py](render.py) | Print items as a human transcript. |
| [status.py](status.py) | Report terminal program status through OSC 7501. |

See the [CLI reference](../../../docs/reference/cli.md) for all commands and options.
