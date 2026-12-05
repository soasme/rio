# Command-line interface

```text
rio login PROVIDER [--method METHOD]
rio run [OPTIONS] TASK
rio version
```

A subcommand is required. Bare `rio` prints usage to stderr and exits with status 2.
Use `rio --help` to print help and exit successfully.

## `rio login`

Saves credentials for a provider.

| Argument | Description |
| --- | --- |
| `PROVIDER` | Provider name. |
| `--method METHOD` | Authentication method, if applicable. |

## `rio run`

Runs a task until the model replies without a tool call. A sole Markdown file is
read as task text; otherwise the positional arguments are joined into the task.
Providers come from the configured catalog; each run selects one provider and model.

| Option | Description |
| --- | --- |
| `--provider NAME` | Provider to use. |
| `-m`, `--model MODEL` | Model to use. |
| `--cwd PATH` | Project directory. |
| `-t`, `--thinking LEVEL` | Reasoning-effort level. |
| `--agents-md PATH` | Project instructions file. Defaults to `AGENTS.md` in the working directory when present. |
| `-r`, `--resume SESSION_ID` | Continue a session. TASK, if given, becomes a new message. |
| `--output human\|json` | Output format; defaults to `human`. |

A resumed session keeps its directory, provider, model, and thinking level
unless options override them. A finished session needs a TASK to continue. See
[sessions](https://github.com/soasme/rio/blob/main/docs/guides/sessions.md).

`human` prints the task, replies, and commands with their output to stdout, and
meter lines and notes to stderr, followed by the session ID.
`json` prints one transcript item per line with `session_id`, then a final
`{"session_id": ..., "meta": ...}` line with the status, final reply, and meter.

`rio run` exits 0 when the model finishes, and 1 on an error.

`rio run` reports its status to the terminal with
[OSC 7501](https://mitchellh.com/writing/program-status-osc7501) on stderr:
`working` while it runs, then `done`, `error`, or `idle` on interrupt. It reports
when stderr is a terminal and `TERM` is not `dumb`. Set `RIO_PROGRAM_STATUS=1` or
`RIO_PROGRAM_STATUS=0` to force reporting on or off.

## `rio version`

Prints the installed version.
