# Lean behavior models

Run `lake build` in this directory. CI builds all targets.

| Model | Python behavior |
| --- | --- |
| `RioEvals.lean` | Required tests must finish and pass; zero exits, skips, missing tests, and timeouts cannot bypass grading. A trial passes only if the agent exited 0 and its scenario was exercised. Comparisons require stable inputs and all scheduled trials. Failed attempts contribute to cost, and unknown usage is not free. (`evals/sandbox.py`, `evals/run.py`, `evals/metrics.py`) |
| `RioAgent.lean` | Bounded model-chosen timeouts; shown output is bounded and short output is unchanged; MCP notifications get no reply, known methods are answered, unknown methods and bad JSON are errors; only `bash` is listed and other tool names are tool errors; one distinct output file per call; launch files are restored or removed; every agent CLI gets the rio server (`rio.tools`, `rio.mcp`, `rio.agents`, `rio.cli`) |
| `RioCli.lean` | Required subcommands, known `--agent` names, OSC 7501 status override and lifecycle, exit codes taken from the agent CLI, release verification before publishing (`rio.cli`, `rio.cli.status`, `scripts/bumpversion.py`) |

These are independent behavior models, not proofs extracted from Python.
They do not prove process cleanup, the agent CLIs' behavior, or MCP transport details.
Python tests cover the implementation and its failure paths.

See the [CLI reference](../../docs/reference/cli.md).
