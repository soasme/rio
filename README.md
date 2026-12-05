# rio

Rio is a dead simple, autonomous coding agent, based on
[Freehand](https://microsoft.github.io/FreeHand/): give the model a shell, its own
memory, and a meter, and let it decide everything else.
Start a task and Rio runs until the model replies without a tool call.

## Getting Started

Install via `uv`:

```bash
uv tool install rio
```

## Usage

Login to your preferred providers:

* `rio login anthropic`
* `rio login github-copilot`
* `rio login codex`
* ...

Run an ad hoc task:
```
rio run "Fix gh issue 123."
```

The model gets a runtime description of about 200 words and one `bash` tool. Its
context is `transcript.json` in the session directory, which it can edit to drop or
shorten anything. After each turn Rio appends a meter: context size, tokens, cost,
and elapsed time. See [Architecture](docs/explanation/architecture.md).

Rio has no sandbox: commands run with your permissions. Use a container or VM for
code you do not trust.

Run a predefined workflow:

```
rio run task.md
```

The workflow is to write the task in a Markdown file, then run Rio
against it.


You can add a short instruction when invoking it:

```bash
uv run rio run "Follow feature.md, run the tests, and finish the implementation"
```

Use `--provider NAME --model MODEL` to choose a provider and a model.

Rio prints a compact human transcript by default. Use `--output json` for one JSON
item per line. Each human-mode run prints a session id; continue it with
`rio run --resume SESSION_ID [TASK]`.

## Documentation

See the [documentation](docs/README.md) for tutorials, guides, command-line
reference, and an explanation of Rio's architecture.

## Development

```bash
uv run pytest
uv run ruff check .
uv run mypy
```

To run the Lean 4 verification, install [elan](https://github.com/leanprover/elan)
and build the pinned toolchain from the repository root:

```bash
cd tests/lean && lake build
```

See [the Lean behavior models](tests/lean/README.md) for their scope and limits.

* [rio.ai](src/rio/ai/README.md) streams model responses from multiple providers.
* [rio.agent](src/rio/agent.py) runs the loop: one bash tool, an editable transcript,
  and a meter.
* [rio.coding](src/rio/coding/README.md) supplies provider configuration and credentials.
* [rio.cli](src/rio/cli/README.md) runs coding tasks.
