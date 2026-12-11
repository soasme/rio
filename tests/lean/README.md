# Lean behavior models

Run `lake build` in this directory. CI builds all targets.

| Model | Python behavior |
| --- | --- |
| `RioEvals.lean` | Required tests must finish and pass; zero exits, skips, missing tests, and timeouts cannot bypass grading. A trial passes only if the agent exited 0 and its scenario was exercised. Comparisons require stable inputs and all scheduled trials. Failed attempts contribute to cost, and unknown usage is not free. (`evals/sandbox.py`, `evals/run.py`, `evals/metrics.py`) |
| `RioAgent.lean` | MCP notifications get no reply, known methods (including `skills/*`, `resources/*`, `rio/steer`) are answered, unknown methods and bad JSON are errors; only `python` is listed and `bash` or other names are tool errors; one distinct output file per call; only `/dev/null`, `/cmd/clone`, `/cmd/<n>/ctl`, `/net/{cs,dns,<proto>/clone,<proto>/<n>/{ctl,data}}`, `/mnt/mcp/<server>/<tool>`, and `/mnt/ext/<tool>` are writable in OAFS; directory reads and `cmd(3)` `dir` stay inside their root; the `[meter: ...]` line is the last line inside a run and absent outside one; unread steering/MCP events are piggybacked once (`unread -> delivered`), also after the inbox restarts on the same Maildir; repo `.mcp.json` and repo extensions are never auto-loaded, default `env_policy` drops secrets, CRLF HTTP headers are rejected; failing `pre_cmd` / `pre_mcp` hooks and crashing extension guards fail closed, reserved OAFS namespaces are protected, extension continuations stay bounded, and snapshot rollback refuses conflicts without `--force`; the server has no `tasks/*` methods; skill reads require matching sizes and digests and `directoryRead` requires capability; session MCP server name collisions are rejected; ACP rejects session calls before `initialize` and gates `tool_call` / `tool_call_update` forwarding on an active prompt and valid token; desktop CLI `PATH` fallback preserves user `PATH` priority; every agent CLI gets the rio server (`rio.mcp`, `rio.cmd`, `rio.shellenv`, `rio.hooks`, `rio.snapshots`, `rio.inbox`, `rio.extensions`, `rio.vfs`, `rio.mcp_client`, `rio.mcp_skills`, `rio.acp`, `rio.agents`) |
| `RioCli.lean` | Required subcommands, known `--agent` names, OSC 7501 status override and lifecycle, exit codes taken from the agent CLI, release verification before publishing (`rio.cli`, `rio.cli.status`, `scripts/bumpversion.py`) |

Temporal Typing specs in [`specs/`](../../specs) and contracts in `src/rio/tools.py` cover timeouts, shown output, the run lifecycle, Small Python codemode calls, Inferno `cmd(3)` commands under `/cmd/`, Plan 9 `/net/` networking, Plan 9 OAFS v1 `open()` semantics, security boundaries (`shellenv`, repo `.mcp.json` isolation, in-memory ACP MCP broker), user hooks and conflict-checked snapshots, steering and live MCP event inbox delivery, extension lifecycle invariants (`specs/extensions.py`), MCP server/client behavior, MCP extensions (OAuth Client Credentials, Tasks, Skills), and the ACP server state machine; run `uv run tanny check src/rio/tools.py specs`.

These are independent behavior models, not proofs extracted from Python.
They do not prove process cleanup, the agent CLIs' behavior, or MCP/ACP transport details.
Python tests cover the implementation and its failure paths.

See the [CLI reference](../../docs/cli.md).
