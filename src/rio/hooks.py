"""User-configured shell hooks for ``/cmd/`` and external MCP calls.

Hooks are loaded strictly from user-owned ``~/.config/rio/config.json`` under
``"hooks"`` (never from an untrusted repository) and run as the built-in
``shell_hooks`` extension on ``before_cmd``/``after_cmd``/``before_mcp``/``after_mcp``.
Each hook receives a single JSON object on stdin and runs with a bounded timeout in
its own process group:

- ``pre_cmd`` / ``pre_mcp``: a nonzero exit code or timeout blocks the command
  or MCP call and returns stderr/stdout to the model as a ``PermissionError``.
- ``post_cmd`` / ``post_mcp``: best-effort observation after completion.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from rio._util import kill_process_group, load_user_config
from rio.extensions.runtime import ExtensionAPI, ExtensionRuntime
from rio.extensions.types import (
    AfterCmdEvent,
    AfterMcpEvent,
    BeforeCmdEvent,
    BeforeCmdResult,
    BeforeMcpEvent,
    BeforeMcpResult,
    ExtensionContext,
)

HookEvent = Literal["pre_cmd", "post_cmd", "pre_mcp", "post_mcp"]

DEFAULT_HOOK_TIMEOUT_S = 30
MAX_HOOK_TIMEOUT_S = 300
MAX_REASON_CHARS = 500


@dataclass
class HookOutcome:
    """Outcome of running hooks for one lifecycle event."""

    allowed: bool
    reason: str = ""
    command: str = ""
    returncode: int | None = None


def _normalize_hook_commands(value: Any) -> list[str]:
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


@dataclass
class HookConfig:
    """User-configured lifecycle hooks from ``~/.config/rio/config.json``."""

    timeout_s: int = DEFAULT_HOOK_TIMEOUT_S
    pre_cmd: list[str] = field(default_factory=list)
    post_cmd: list[str] = field(default_factory=list)
    pre_mcp: list[str] = field(default_factory=list)
    post_mcp: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.timeout_s, int)
            or isinstance(self.timeout_s, bool)
            or not (1 <= self.timeout_s <= MAX_HOOK_TIMEOUT_S)
        ):
            raise ValueError(f"hooks.timeout_s must be an integer 1..{MAX_HOOK_TIMEOUT_S}")
        self.pre_cmd = _normalize_hook_commands(self.pre_cmd)
        self.post_cmd = _normalize_hook_commands(self.post_cmd)
        self.pre_mcp = _normalize_hook_commands(self.pre_mcp)
        self.post_mcp = _normalize_hook_commands(self.post_mcp)

    @property
    def enabled(self) -> bool:
        return bool(self.pre_cmd or self.post_cmd or self.pre_mcp or self.post_mcp)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HookConfig:
        return cls(
            timeout_s=data.get("timeout_s", DEFAULT_HOOK_TIMEOUT_S),
            pre_cmd=data.get("pre_cmd", []),
            post_cmd=data.get("post_cmd", []),
            pre_mcp=data.get("pre_mcp", []),
            post_mcp=data.get("post_mcp", []),
        )


def load_hooks(home: Path | None = None) -> HookConfig:
    """Read optional ``hooks`` from ``~/.config/rio/config.json``; never from a repo."""
    section = load_user_config(home).get("hooks")
    return HookConfig.from_dict(section) if isinstance(section, dict) else HookConfig()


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
                with suppress(subprocess.TimeoutExpired, OSError, ValueError):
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


def install_hooks(runtime: ExtensionRuntime, config: HookConfig, cwd: Path) -> None:
    """Register ``config``'s shell hooks as the ``shell_hooks`` extension, after any others."""
    loaded = {info.name for info in runtime.loaded_extensions()}
    if not config.enabled or "shell_hooks" in loaded:
        return
    runner = HookRunner(config, cwd=cwd)

    def block(event: HookEvent, payload: dict[str, Any]) -> str | None:
        outcome = runner.run(event, payload)
        return None if outcome.allowed else f"{event} hook: {outcome.reason}"

    def before_cmd(ev: BeforeCmdEvent, ctx: ExtensionContext) -> BeforeCmdResult | None:
        reason = block("pre_cmd", {"command": ev.command, "timeout_s": ev.timeout_s})
        return None if reason is None else BeforeCmdResult(block=True, reason=reason)

    def after_cmd(ev: AfterCmdEvent, ctx: ExtensionContext) -> None:
        payload = {"job_id": ev.job_id, "command": ev.command}
        runner.run("post_cmd", {**payload, "status": ev.status, "returncode": ev.returncode})

    def before_mcp(ev: BeforeMcpEvent, ctx: ExtensionContext) -> BeforeMcpResult | None:
        payload = {"server": ev.server, "tool": ev.tool, "arguments": ev.arguments}
        reason = block("pre_mcp", payload)
        return None if reason is None else BeforeMcpResult(block=True, reason=reason)

    def after_mcp(ev: AfterMcpEvent, ctx: ExtensionContext) -> None:
        payload = {"server": ev.server, "tool": ev.tool, "arguments": ev.arguments}
        runner.run("post_mcp", {**payload, "is_error": ev.is_error})

    def setup(rio: ExtensionAPI) -> None:
        if config.pre_cmd:
            rio.on("before_cmd", before_cmd)
        if config.post_cmd:
            rio.on("after_cmd", after_cmd)
        if config.pre_mcp:
            rio.on("before_mcp", before_mcp)
        if config.post_mcp:
            rio.on("after_mcp", after_mcp)

    runtime.load_setup("shell_hooks", setup, source="~/.config/rio/config.json", replaceable=True)
