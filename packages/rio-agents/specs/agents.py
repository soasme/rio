"""rio-agents (`rio_agents.Pool`): bounded, non-blocking subagents.

At most `LIMIT` subagents run at once and none nests deeper than `MAX_DEPTH`.
Every started subagent is running or has ended, and every ending reaches the
parent's inbox exactly once, so the parent never has to block on `wait`.

Expected:
    agents_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Protocol

from temporal_typing import (
    Action,
    Constant,
    Init,
    Invariant,
    Model,
    Modifies,
    Requires,
    State,
    prime,
    spec,
)


@spec(
    init=Init(
        lambda s: (
            s.running == 0
            and s.started == 0
            and s.ended == 0
            and s.notified == 0
            and s.deepest == 0
        )
    ),
    bounded=Invariant(lambda s: s.running <= s.LIMIT),
    shallow=Invariant(lambda s: s.deepest <= s.MAX_DEPTH),
    accounted=Invariant(lambda s: s.started == s.running + s.ended),
    each_ending_notified_once=Invariant(lambda s: s.notified == s.ended),
)
class AgentsSpec(Protocol):
    LIMIT: Constant[int]
    MAX_DEPTH: Constant[int]
    BUDGET: Constant[int]
    running: State[int]
    started: State[int]
    ended: State[int]
    notified: State[int]
    deepest: State[int]

    def run(
        self, parent_depth: int
    ) -> Annotated[
        None,
        Requires(
            lambda s, parent_depth: (
                s.started < s.BUDGET
                and s.running < s.LIMIT
                and parent_depth + 1 <= s.MAX_DEPTH
                and parent_depth >= 0
            )
        ),
        Action(
            lambda s, parent_depth: (
                prime(s.running) == s.running + 1
                and prime(s.started) == s.started + 1
                and prime(s.deepest) == max(s.deepest, parent_depth + 1)
            )
        ),
        Modifies("running", "started", "deepest"),
    ]: ...

    def end(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.running > 0),
        # Pool._run: record the ending, then one ctx.steer to the parent.
        Action(
            lambda s: (
                prime(s.running) == s.running - 1
                and prime(s.ended) == s.ended + 1
                and prime(s.notified) == s.notified + 1
            )
        ),
        Modifies("running", "ended", "notified"),
    ]: ...


agents_model = Model(
    AgentsSpec,
    constants={"LIMIT": 2, "MAX_DEPTH": 2, "BUDGET": 4},
    domains={int: (0, 1, 2, 3)},
    check_deadlock=False,
)
