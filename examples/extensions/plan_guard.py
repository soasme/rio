"""Example Rio extension: block destructive commands and run a follow-up review pass.

Load with:
    rio run -e examples/extensions/plan_guard.py "Implement feature X"
"""

from __future__ import annotations

from rio.extensions import (
    BeforeCmdEvent,
    BeforeCmdResult,
    BeforeRunEvent,
    BeforeRunResult,
    ExtensionAPI,
    ExtensionContext,
    RunEndEvent,
    RunEndResult,
)

BLOCKED_PATTERNS = ("rm -rf /", "git push --force", "git reset --hard")


def setup(rio: ExtensionAPI) -> None:
    rio.register_flag(
        "review-pass",
        flag_type="bool",
        default=False,
        description="Run one automated verification pass after a successful turn",
    )

    def add_plan_guidance(ev: BeforeRunEvent, ctx: ExtensionContext) -> BeforeRunResult:
        if ev.iteration == 0:
            return BeforeRunResult(
                append_system="List the repository with open('.').read() before editing files."
            )
        return BeforeRunResult()

    def guard_cmd(ev: BeforeCmdEvent, ctx: ExtensionContext) -> BeforeCmdResult:
        for pattern in BLOCKED_PATTERNS:
            if pattern in ev.command:
                return BeforeCmdResult(block=True, reason=f"Blocked command matching {pattern!r}")
        return BeforeCmdResult()

    def maybe_review(ev: RunEndEvent, ctx: ExtensionContext) -> RunEndResult | None:
        if ev.iteration == 0 and ev.returncode == 0 and ctx.get_flag("review-pass"):
            return RunEndResult(
                continue_task="Review your diff, run the test suite via /cmd, and fix any issues."
            )
        return None

    rio.on("before_run", add_plan_guidance)
    rio.on("before_cmd", guard_cmd)
    rio.on("run_end", maybe_review)
