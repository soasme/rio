"""User-configured lifecycle hooks for ``/rio/cmd/`` and external MCP calls.

Hooks are loaded strictly from user-owned ``~/.rio/config.json`` under
``"hooks"`` (never from an untrusted repository). Each hook receives a single
JSON object on stdin and runs with a bounded timeout in its own process group:

- ``pre_cmd`` / ``pre_mcp``: a nonzero exit code or timeout blocks the command
  or MCP call and returns stderr/stdout to the model as a ``PermissionError``.
- ``post_cmd`` / ``post_mcp``: best-effort observation after completion.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

HookEvent = Literal["pre_cmd", "post_cmd", "pre_mcp", "post_mcp"]
PreHookEvent = Literal["pre_cmd", "pre_mcp"]

DEFAULT_HOOK_TIMEOUT_S = 30
MAX_HOOK_TIMEOUT_S = 300
MAX_REASON_CHARS = 500


class HookBlockedError(PermissionError):
    """Raised when a ``pre_cmd`` or ``pre_mcp`` hook rejects an operation."""


class HookOutcome(BaseModel):
    """Outcome of running hooks for one lifecycle event."""

    allowed: bool
    reason: str = ""
    command: str = ""
    returncode: int | None = None


class HookConfig(BaseModel):
    """User-configured lifecycle hooks from ``~/.rio/config.json``."""

    model_config = ConfigDict(extra="ignore")

    timeout_s: int = Field(default=DEFAULT_HOOK_TIMEOUT_S, ge=1, le=MAX_HOOK_TIMEOUT_S)
    pre_cmd: list[str] = Field(default_factory=list)
    post_cmd: list[str] = Field(default_factory=list)
    pre_mcp: list[str] = Field(default_factory=list)
    post_mcp: list[str] = Field(default_factory=list)

    @field_validator("pre_cmd", "post_cmd", "pre_mcp", "post_mcp", mode="before")
    @classmethod
    def _normalize_commands(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            return [text] if text else []
        if isinstance(value, list):
            out: list[str] = []
            for item in value:
                if not isinstance(item, str):
                    raise ValueError("Hook commands must be strings")
                text = item.strip()
                if text:
                    out.append(text)
            return out
        raise ValueError("Hook entry must be a command string or list of command strings")


def load_hooks(home: Path | None = None) -> HookConfig:
    """Read optional ``hooks`` from ``~/.rio/config.json``; never from a repo."""
    rio_home = home or (Path.home() / ".rio")
    path = rio_home / "config.json"
    if not path.is_file():
        return HookConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return HookConfig()
    if not isinstance(raw, dict):
        return HookConfig()
    section = raw.get("hooks")
    if not isinstance(section, dict):
        return HookConfig()
    return HookConfig.model_validate(section)


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


def _trim_reason(stderr: str, stdout: str, returncode: int) -> str:
    text = stderr.strip() or stdout.strip() or f"exit status {returncode}"
    if len(text) > MAX_REASON_CHARS:
        return text[: MAX_REASON_CHARS - 3] + "..."
    return text


class HookRunner:
    """Execute user-configured ``pre_*`` and ``post_*`` lifecycle hooks."""

    def __init__(self, config: HookConfig | None = None, *, cwd: Path | None = None) -> None:
        self.config = config if config is not None else HookConfig()
        self.cwd = cwd.resolve() if cwd is not None else None

    def commands_for(self, event: HookEvent) -> list[str]:
        return list(getattr(self.config, event))

    def run(
        self,
        event: HookEvent,
        payload: dict[str, Any],
        *,
        cwd: Path | None = None,
    ) -> HookOutcome:
        """Run all hooks configured for ``event``."""
        commands = self.commands_for(event)
        if not commands:
            return HookOutcome(allowed=True)
        run_cwd = (cwd or self.cwd or Path.cwd()).resolve()
        stdin_text = json.dumps({"event": event, "cwd": str(run_cwd), **payload}) + "\n"
        blocking = event in ("pre_cmd", "pre_mcp")
        for command in commands:
            try:
                proc = subprocess.Popen(
                    ["bash", "-c", command],
                    cwd=run_cwd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
            except OSError as exc:
                if blocking:
                    return HookOutcome(
                        allowed=False,
                        reason=f"failed to start hook: {exc}",
                        command=command,
                    )
                continue
            try:
                stdout, stderr = proc.communicate(stdin_text, timeout=self.config.timeout_s)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                with suppress(OSError, ValueError):
                    proc.communicate(timeout=2)
                if blocking:
                    return HookOutcome(
                        allowed=False,
                        reason=f"timed out after {self.config.timeout_s}s",
                        command=command,
                    )
                continue
            if proc.returncode != 0 and blocking:
                return HookOutcome(
                    allowed=False,
                    reason=_trim_reason(stderr, stdout, proc.returncode),
                    command=command,
                    returncode=proc.returncode,
                )
        return HookOutcome(allowed=True)

    def check(
        self,
        event: PreHookEvent,
        payload: dict[str, Any],
        *,
        cwd: Path | None = None,
    ) -> None:
        """Run ``pre_*`` hooks and raise :class:`HookBlockedError` if rejected."""
        outcome = self.run(event, payload, cwd=cwd)
        if not outcome.allowed:
            raise HookBlockedError(f"Hook {event} blocked: {outcome.reason}")
