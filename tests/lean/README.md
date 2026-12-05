# Lean behavior models

Run `lake build` in this directory. CI builds all targets.

| Model | Python behavior |
| --- | --- |
| `RioEvals.lean` | Required tests must finish and pass; zero exits, skips, missing tests, and timeouts cannot bypass grading. A trial passes only if the run ended cleanly and its scenario was exercised. Comparisons require stable inputs and all scheduled trials. Failed attempts contribute to cost, and unknown usage is not free. (`evals/sandbox.py`, `evals/run.py`, `evals/metrics.py`) |
| `RioAgent.lean` | The loop ends exactly when a reply has no tool call and was not cut off; provider errors stop it; each completed turn appends one meter; a transcript edit replaces the saved items and keeps items added since; a broken edit keeps the transcript and adds a note; timeouts are bounded; shown output is bounded and short output is unchanged; AGENTS.md resolution; a finished session needs a task to continue (`rio.agent`, `rio.cli.run`) |
| `RioAI.lean` | Final-only provider outcomes, fragment order, retry isolation, missing terminal errors, truncation priority and retry limits (`rio.ai.provider`, `rio.ai.retry`) |
| `RioCli.lean` | Transcript items routed to stdout or stderr with a bounded output tail, catalog-only provider definitions with login saving only the default provider and preserving preferences, unknown keys, and catalog bytes, ignored retired preferences, strict explicit thinking levels, stable login/request credential keys, catalog-only provider resolution, model/provider/kind API precedence and model/provider/protocol compat precedence independent of provider names and URLs, OSC 7501 status override and lifecycle (`rio.cli.render`, `rio.cli.status`) |

These are independent behavior models, not proofs extracted from Python.
They do not prove process cleanup, transport behavior, or file system durability.
Python tests cover the implementation and its failure paths.

`RioCli.lean` also models required subcommands: a missing command exits with status 2,
and a selected command proceeds to dispatch (`rio.cli`).
It also models release checks with bundled model refresh enabled by default and an explicit
opt-out that preserves verification (`scripts/bumpversion.py`).
It also models OAuth refresh: the runtime resolver refreshes only expired credentials
(`rio.coding.provider_runtime`).

See the [CLI reference](../../docs/reference/cli.md) and the
[glossary](../../docs/glossary.md).
