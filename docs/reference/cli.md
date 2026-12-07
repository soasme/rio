# Command-line interface

```text
rio run [-a AGENT] [-m MODEL] [--cwd PATH] TASK...
rio mcp [--cwd PATH] [--out PATH]
rio version
```

A subcommand is required. Bare `rio` prints usage to stderr and exits with status 2.

## `rio run`

Runs a task with an agent CLI in headless mode and Rio's `bash` tool over MCP.
A sole Markdown file is read as task text; otherwise the arguments are joined.

| Option | Description |
| --- | --- |
| `-a`, `--agent claude\|codex\|gemini\|agy` | Agent CLI; defaults to `claude`. It must be installed and logged in. |
| `-m`, `--model MODEL` | Model name, passed to the agent CLI. |
| `--cwd PATH` | Project directory; defaults to the current directory. |

The agent CLI writes to the terminal directly. Rio then prints `Run: DIR` on
stderr and exits with the CLI's exit code; 1 if `--cwd` does not exist or the CLI
cannot be launched, 130 on interrupt.

`rio run` reports its status to the terminal with
[OSC 7501](https://mitchellh.com/writing/program-status-osc7501) on stderr:
`working` while it runs, then `done`, `error`, or `idle` on interrupt. It reports
when stderr is a terminal and `TERM` is not `dumb`. Set `RIO_PROGRAM_STATUS=1` or
`RIO_PROGRAM_STATUS=0` to force reporting on or off.

## `rio mcp`

Serves the `bash` tool over stdio MCP until stdin closes.

| Option | Description |
| --- | --- |
| `--cwd PATH` | Directory commands run in; defaults to the current directory. |
| `--out PATH` | Directory for full command output; defaults to a new `~/.rio/runs/RUN_ID/out`. |

`bash` takes `command` and an optional `timeout_s` (1 to 86400, default 120). It
returns combined stdout and stderr ending in `[exit N, Ts]` or
`[killed after Ns timeout]`. Output over 40,000 bytes shows its head and tail and
the path of the full output.

## `rio version`

Prints the installed version.
