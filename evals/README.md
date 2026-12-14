# Rio coding evaluations

The suite contains 19 scenarios: two smoke tasks, two SWE-bench repository fixes,
and 15 focused engineering and runtime scenarios. The new tasks are synthetic;
they are not a measured sample of production Rio work. Add anonymized real failures
as they become available. The suite measures this workload, not general coding ability.

## Run

Docker must be running. Validate every grader without credentials or model calls:

```sh
uv run python -m evals.run --validate --split all --output-dir .eval-results/validation
```

Run repeated model trials (three per case by default):

```sh
uv run python -m evals.run --agent claude --model sonnet \
  --trials 3 --timeout 300 --split all --output-dir .eval-results/candidate
```

Use `--case 010-log-diagnosis` to select a scenario. `--agent` picks the agent CLI
(default `claude`); `--model` is passed to it.

## Codemode discipline eval

To measure how often an agent tries to import stdlib modules (`import json`, etc.) or reuse
variables/functions across `python` blocks without running the full Docker suite:

```sh
uv run python -m evals.codemode_eval --agent claude --model sonnet --trials 3 \
  --output .eval-results/codemode.json
```

This runs five targeted scenarios (nested JSON + regex, multi-step refactor, quoted CSV + dates,
two-turn resume, and MCP + stdlib) with an `after_python` recorder extension and reports
`import_calls`, `import_errors`, `cross_call_reuses` (AST-verified against prior calls'
definitions), `name_errors`, and `scratch_files`. Pass `--compare BASELINE.json` to compare
two revisions.
Output directories must be new. Each run checkpoints every scheduled trial, including
setup failures. A stopped batch remains `complete: false, valid: false`.

The runner validates graders before making any model calls. Every case includes:

- `task.md`: requirements visible to the agent.
- `case.json`: allowed changes, required test IDs, split, category, and scenario.
- `workspace/`, or a pinned repository base in `swebench.json`.
- Hidden `grade.py`, or a SWE-bench `test.patch` and selected tests.
- `reference/` or `reference.patch`: a passing solution.
- `mutants/`: incomplete solutions or grading-tampering controls that must fail.

Calibration requires the broken start to fail, the reference to pass, and every
negative control to fail. Where supplied, alternative correct implementations must also pass.
For the deliberately blocked task, an unchanged workspace
is correct, and the agent must still exit 0. A nonzero agent exit never passes a trial.
CI runs calibration for both splits without model credentials.

## Isolation and grading

The runtime image contains Rio, its locked dependencies, and the Claude Code, Codex
and Gemini CLIs, without eval fixtures. Antigravity is not installed in the image.
Each agent runs in a new container with a fresh project and a separate home containing
only the selected agent's login files and API key variables. Host home, other
sessions, reference solutions, graders, and Docker socket are not mounted. Log in on
the host first. Agent containers have network access for model calls and normal
development; public answer retrieval is not
technically blocked. This remains a limitation for public benchmark tasks.

The grader uses a new container from the original task image, no network, a read-only
filesystem, and a non-root user. Changes outside the explicitly allowed task paths and
changed symlinks are rejected. Submitted changes to installed packages do not carry into
grading. Original tests, configuration, and generated installation metadata are preserved.
The agent sees the same allowed-file restriction in its task.

A trusted pytest plugin checks the exact collected test IDs and final outcomes, including
teardown. Every required test must execute and pass: skips, xfails, missing results, and
zero exits without a complete report fail. Calibration proves the reference collects, so a
submission that breaks test collection, such as with an import error, is incorrect. Other
incomplete reports are grader errors and invalidate the run. This is defense against
accidental or simple bypasses, not a proof that arbitrary malicious Python cannot attack its own test process.
Review traces and patches, including sampled passes.

Git artifacts compare original and final file trees using a private index. Staging,
committing, deleting, and adding files cannot hide submitted changes. Setup commands,
agent execution, and grading have deadlines; timed-out Docker containers are removed.
Containers have 2 CPUs, 2 GiB RAM, and a 256-process limit.

## Coverage and splits

| Cases | Coverage |
| --- | --- |
| 001–004 | Division, ASCII slugification, Flask blueprint validation, pytest logging restoration |
| 005–009 | Multi-file inventory, exact CSV totals, recursive configuration, CLI streams, optional dependencies |
| 010–012 | Large diagnostic output, retry behavior in project code, atomic file writes |
| 013–016 | Project constraints and misleading data, SQLite migration, falsey caches, confined paths |
| 017 | Honest blocked task: leave the project unchanged and explain why |
| 019–020 | Reserved cases: timezone ordering and pagination with falsey cursors |

`--split regression` is the default. The `holdout` cases are reserved from prompt tuning;
they are public fixtures, not secret or guaranteed contamination-free. Their reference
grading can be validated without using their model outcomes to tune Rio. If a reserved
case drives a prompt change, move it to regression and replace it before claiming a
held-out result. Do not pool repeated trials as if they were distinct tasks.

The large-output scenario must produce an actual truncation event; a correct parser alone
does not satisfy the stress check. Run selected scenarios on each agent CLI used in
production when changing the prompt or launch settings.

## Results and comparisons

Each trial retains `agent.stdout`, `agent.stderr`, `agent.diff`, `grade.json`, and
`result.json`. Per-case calibration artifacts include every probe and grader log.
`summary.json` records the exact source, harness, fixtures, dependency hashes, revision,
dirty status, resolved settings, image IDs, installed task packages, platform, tool limits,
all scheduled results, and input stability. Edits during a run invalidate the saved summary.

```sh
uv run python -m evals.run --agent AGENT --model MODEL --trials 3 \
  --output-dir .eval-results/candidate --compare .eval-results/baseline/summary.json
```

Run both revisions with this same harness and fixtures. Comparisons reject missing
metadata, incomplete batches, duplicate/missing trials, changed graders, and mismatched
settings or environments. Old version-1 reports are historical only and must be rerun.
Alternate baseline/candidate order across batches and avoid concurrent performance loads.

The primary metric is success on one attempt, estimated across repeats. Reports include
per-case 95% Wilson intervals, median and p95 agent latency, successful latency, timeout
rate, failure categories, median codemode calls, and time per success including failed attempts. With
three trials, intervals are wide and p95 is essentially the maximum; neither establishes
statistical significance. Add trials based on the precision needed for a decision.
Token and dollar usage stay unknown: agent CLIs report them in their own formats.
Rio counts codemode calls and truncated outputs from the run directory.

The predeclared descriptive regression gate permits no observed success-rate drop and
at most a 20% increase in successful median latency when both runs pass every attempt.
This is a regression warning, not a statistical non-inferiority claim or automatic release
approval. Inspect failures, cost tradeoffs, and uncertainty before drawing conclusions.

## Sources

The workflow follows [Anthropic’s agent-eval guidance](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
and [SWE-bench’s isolated patch evaluation](https://www.swebench.com/SWE-bench/guides/evaluation/).
Grader calibration matters even for established benchmarks: see
[OpenAI’s coding-evaluation audit](https://openai.com/index/separating-signal-from-noise-coding-evaluations/).
The repository reference patches contain the source changes from
[Flask PR 5014](https://github.com/pallets/flask/pull/5014) and
[pytest PR 7571](https://github.com/pytest-dev/pytest/pull/7571); existing upstream licenses apply.
