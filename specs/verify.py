"""Completion gate (`rio.api.run(verify=...)`, `rio run --verify`).

A run with a verify command ends `done` only when the last check passed: the
agent cannot claim done while the checks fail. A failed check goes back to the
agent at most `max_fixes` times, so every run ends.

Expected:
    verify_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Constant,
    Fairness,
    Init,
    Invariant,
    Model,
    Modifies,
    Property,
    Requires,
    State,
    eventually,
    implies,
    prime,
    spec,
    weak_fairness,
)

Phase = Literal["agent", "check", "done", "failed"]


@spec(
    init=Init(lambda s: s.phase == "agent" and s.fixes == 0 and not s.passed),
    done_only_when_passed=Invariant(lambda s: implies(s.phase == "done", s.passed)),
    failed_only_after_all_fixes=Invariant(
        lambda s: implies(s.phase == "failed", s.fixes == s.max_fixes and not s.passed)
    ),
    fixes_bounded=Invariant(lambda s: s.fixes <= s.max_fixes),
    fair=Fairness(
        lambda s: (
            weak_fairness(s.agent_exits())
            and weak_fairness(s.check(True))
            and weak_fairness(s.check(False))
        )
    ),
    run_ends=Property(lambda s: eventually(s.phase == "done" or s.phase == "failed")),
)
class VerifySpec(Protocol):
    max_fixes: Constant[int]
    phase: State[Phase]
    fixes: State[int]
    passed: State[bool]

    def agent_exits(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "agent"),
        Action(lambda s: prime(s.phase) == "check"),
        Modifies("phase"),
    ]: ...

    def check(
        self, ok: bool
    ) -> Annotated[
        None,
        Requires(lambda s, ok: s.phase == "check"),
        Action(
            lambda s, ok: (
                prime(s.passed) == ok
                and prime(s.phase)
                == ("done" if ok else ("agent" if s.fixes < s.max_fixes else "failed"))
                and prime(s.fixes) == (s.fixes + 1 if not ok and s.fixes < s.max_fixes else s.fixes)
            )
        ),
        Modifies("passed", "phase", "fixes"),
    ]: ...


verify_model = Model(VerifySpec, constants={"max_fixes": 3}, check_deadlock=False)
