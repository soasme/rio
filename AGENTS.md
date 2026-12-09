# AGENTS.md

* When implementing, follow YAGNI pattern.
* Use Python standard library `dataclasses` for structured records instead of TypedDict. Keep dictionaries for JSON payloads.
* All Python functions and methods must annotate parameters and return values (except implicit self and cls).
* After implementing, update Lean and Temporal Typing verification and pass `make check` (`ruff check`, `ruff format --check`, `ty check`, `pytest`, `tanny check`, `make build-docs`, and `lake build` in `tests/lean`).
* Before changing code, create `.worktrees/<name>`.
* When commiting code and creating a PR, use conventional message.
* When raise a PR, summarize the current topic visually. Pick the smallest view that makes the key point clear.
* When answering, keep text short and concise.
* When composing text, remove emojis, fluff, cheerful filler text and use concise, clear, simple language.
* When adding parameters, ensure API's simplicity and Orthogonality.
* When writing issues, follow the templates under `.github/ISSUE_TEMPLATE/`.
* To bump a version, run `python3 scripts/bumpversion.py [major|minor|patch] -y`.
