"""User-owned Markdown prompt templates with single-pass argument substitution.

Templates live strictly in ``~/.config/rio/prompts/<name>.md`` (never auto-loaded
from an untrusted repository). Optional YAML frontmatter may declare ``description``
and ``argument-hint``.

Supported single-pass (non-recursive) placeholders:
- ``$1``, ``$2``, ... — positional argument (1-based; empty if omitted)
- ``$@`` or ``$ARGUMENTS`` — all arguments joined by spaces
- ``${N:-default}`` — positional argument N, or ``default`` when omitted/empty
- ``${@:-default}`` — all arguments, or ``default`` when none supplied
- ``${@:N}`` / ``${@:N:L}`` — 1-based slice of arguments (optionally of length ``L``)
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from rio._util import config_dir

TEMPLATE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PLACEHOLDER_RE = re.compile(
    r"\$\{(?P<brace_idx>[1-9][0-9]*):-(?P<brace_default>[^}]*)\}"
    r"|\$\{@:-(?P<all_default>[^}]*)\}"
    r"|\$\{@:(?P<slice_start>[1-9][0-9]*)(?::(?P<slice_len>[0-9]+))?\}"
    r"|\$(?P<pos>[1-9][0-9]*)"
    r"|\$ARGUMENTS\b"
    r"|\$@"
)


@dataclass
class PromptTemplate:
    """One user-owned Markdown prompt template."""

    name: str
    path: Path
    body: str
    description: str = ""
    argument_hint: str = ""


def _parse_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, raw
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            meta: dict[str, str] = {}
            for line in lines[1:idx]:
                key, sep, val = line.partition(":")
                if sep and key.strip():
                    cleaned = val.strip().strip('"').strip("'")
                    meta[key.strip()] = cleaned
            body = "\n".join(lines[idx + 1 :]).lstrip("\n")
            return meta, body
    return {}, raw


def prompts_dir(home: Path | None = None) -> Path:
    """User-owned directory holding Markdown prompt templates."""
    return (home if home is not None else config_dir()) / "prompts"


def list_prompts(home: Path | None = None) -> list[PromptTemplate]:
    """Discover all valid ``*.md`` prompt templates under ``~/.config/rio/prompts/``."""
    directory = prompts_dir(home)
    if not directory.is_dir():
        return []
    templates: list[PromptTemplate] = []
    for path in sorted(directory.iterdir(), key=lambda p: p.name):
        if path.name.startswith(".") or path.name.startswith("_"):
            continue
        if not path.is_file() or path.suffix.lower() != ".md" or path.is_symlink():
            continue
        name = path.stem
        if not TEMPLATE_NAME_RE.fullmatch(name):
            continue
        meta, body = _parse_frontmatter(path.read_text(encoding="utf-8"))
        templates.append(
            PromptTemplate(
                name=name,
                path=path.resolve(),
                body=body,
                description=meta.get("description", ""),
                argument_hint=meta.get("argument-hint", ""),
            )
        )
    return templates


def load_prompt(name: str, *, home: Path | None = None) -> PromptTemplate:
    """Load one named prompt template from ``~/.config/rio/prompts/<name>.md``."""
    if not TEMPLATE_NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid prompt template name: {name!r}")
    path = prompts_dir(home) / f"{name}.md"
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(f"Unknown prompt template: {name!r} (expected {path})")
    meta, body = _parse_frontmatter(path.read_text(encoding="utf-8"))
    return PromptTemplate(
        name=name,
        path=path.resolve(),
        body=body,
        description=meta.get("description", ""),
        argument_hint=meta.get("argument-hint", ""),
    )


def substitute_prompt(body: str, args: Sequence[str] = ()) -> str:
    """Substitute positional and slice placeholders in a single non-recursive pass."""
    items = list(args)
    joined = " ".join(items)

    def _replace(match: re.Match[str]) -> str:
        brace_idx = match.group("brace_idx")
        if brace_idx is not None:
            idx = int(brace_idx) - 1
            val = items[idx] if 0 <= idx < len(items) else ""
            return val if val else match.group("brace_default")
        all_default = match.group("all_default")
        if all_default is not None:
            return joined if joined else all_default
        slice_start = match.group("slice_start")
        if slice_start is not None:
            start = int(slice_start) - 1
            raw_len = match.group("slice_len")
            if raw_len is None:
                return " ".join(items[start:])
            return " ".join(items[start : start + int(raw_len)])
        pos = match.group("pos")
        if pos is not None:
            idx = int(pos) - 1
            return items[idx] if 0 <= idx < len(items) else ""
        return joined

    return _PLACEHOLDER_RE.sub(_replace, body)


def render_prompt(name: str, args: Sequence[str] = (), *, home: Path | None = None) -> str:
    """Load and render a named user prompt template with ``args``."""
    return substitute_prompt(load_prompt(name, home=home).body, args)
