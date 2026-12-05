"""Run a task in a session directory."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from rio.agent import PROMPT, Item, Meta, Session, run
from rio.cli.render import render
from rio.coding.context import load_agents_md
from rio.coding.paths import RioPaths
from rio.coding.provider_config import (
    load_provider_settings,
    resolve_provider_selection,
    resolve_startup_thinking_level,
)
from rio.coding.provider_runtime import create_model_provider
from rio.coding.system_prompt import format_project_context
from rio.coding.thinking import ThinkingLevel


async def run_session(
    prompt: str,
    *,
    cwd: Path | None = None,
    provider_name: str | None = None,
    model: str | None = None,
    thinking_level: ThinkingLevel | None = None,
    resume: str | None = None,
    output_mode: str = "human",
    agents_md: Path | None = None,
) -> tuple[bool, str]:
    """Start or continue a session; a resumed session takes ``prompt`` as a new message."""
    session_id = resume or uuid.uuid4().hex
    path = _session_path(resume, session_id)
    saved = Session.open(path) if resume else None
    if saved is not None:
        if saved.meta.status == "done" and not prompt:
            raise ValueError("The session is done; give a TASK to continue it")
        cwd = cwd or Path(saved.meta.cwd)
        provider_name = provider_name or saved.meta.provider
        model = model or saved.meta.model
        thinking_level = thinking_level or saved.meta.thinking
    cwd = (cwd or Path.cwd()).resolve()
    if not cwd.is_dir():
        raise ValueError(f"Working directory does not exist: {cwd}")
    selection = resolve_provider_selection(
        load_provider_settings(), provider_name=provider_name, model=model
    )
    thinking_level = resolve_startup_thinking_level(
        selection.provider, selection.model, cli_override=thinking_level
    )
    context = load_agents_md(cwd, agents_md)
    provider = create_model_provider(
        selection.provider, model=selection.model, thinking_level=thinking_level
    )
    try:
        settings = {
            "cwd": str(cwd),
            "provider": selection.provider.name,
            "model": selection.model,
            "thinking": thinking_level,
        }
        if saved is None:
            session = Session.create(path, Meta.model_validate(settings))
        else:
            session = saved
            session.meta = session.meta.model_copy(update=settings)

        def publish(item: Item) -> None:
            if output_mode == "json":
                print(json.dumps({"session_id": session_id, **item}), flush=True)
            else:
                render(item)

        if prompt:
            session.items.append({"user": prompt})
            publish({"user": prompt})
        system = PROMPT.format(cwd=cwd, transcript=session.transcript) + format_project_context(
            (context,) if context else ()
        )
        ok = await run(session, provider, system, publish)
        if output_mode == "json":
            print(json.dumps({"session_id": session_id, "meta": session.meta.model_dump()}))
        return ok, session_id
    finally:
        await provider.aclose()


def _session_path(resume: str | None, session_id: str) -> Path:
    if resume is not None and (
        len(resume) != 32 or any(c not in "0123456789abcdef" for c in resume)
    ):
        raise ValueError("Expected a 32-character session ID")
    path = RioPaths().sessions_dir / session_id
    if resume and not (path / "meta.json").is_file():
        raise ValueError(f"No Session found with id '{resume}'")
    return path
