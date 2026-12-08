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
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from rio._util import kill_process_group, load_user_config

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionAPI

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
    section = load_user_config(home).get("hooks")
    return HookConfig.model_validate(section) if isinstance(section, dict) else HookConfig()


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
                kill_process_group(proc)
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

    def has_hooks(self) -> bool:
        return bool(
            self.config.pre_cmd
            or self.config.post_cmd
            or self.config.pre_mcp
            or self.config.post_mcp
        )


def register_shell_hooks(rio: ExtensionAPI, runner: HookRunner) -> None:
    """Register user-configured shell hooks onto an ``ExtensionAPI`` instance."""
    if runner.config.pre_cmd:
        rio.on(
            "before_cmd",
            lambda ev, ctx: runner.check(
                "pre_cmd", ev.model_dump(include={"command", "timeout_s"}), cwd=ctx.cwd
            ),
        )
    if runner.config.post_cmd:
        rio.on(
            "after_cmd",
            lambda ev, ctx: _run_void(
                runner,
                "post_cmd",
                ev.model_dump(include={"job_id", "command", "status", "returncode"}),
                ctx.cwd,
            ),
        )
    if runner.config.pre_mcp:
        rio.on(
            "before_mcp",
            lambda ev, ctx: runner.check(
                "pre_mcp", ev.model_dump(include={"server", "tool", "arguments"}), cwd=ctx.cwd
            ),
        )
    if runner.config.post_mcp:
        rio.on(
            "after_mcp",
            lambda ev, ctx: _run_void(
                runner,
                "post_mcp",
                ev.model_dump(include={"server", "tool", "arguments", "is_error"}),
                ctx.cwd,
            ),
        )


def _run_void(runner: HookRunner, event: HookEvent, payload: dict[str, Any], cwd: Path) -> None:
    runner.run(event, payload, cwd=cwd)
