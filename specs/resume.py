"""Resuming a run (`rio.api.run(resume=...)`, `rio run --resume`, `rio.mcp.Server`).

A resumed run reuses its run dir and the agent CLI's session ID. Only a run that is
not running can be resumed, so two launches never share a run dir. Each launch
starts a new `rio mcp`, which numbers output files after the highest one on disk,
so no call's output is overwritten and every launch finishes.

Expected:
    resume_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Protocol

from temporal_typing import (
    Action,
    Fairness,
    Init,
    Invariant,
    Model,
    Modifies,
    Property,
    Requires,
    State,
    implies,
    leads_to,
    prime,
    spec,
    weak_fairness,
)


@spec(
    init=Init(
        lambda s: (
            not s.active and s.launches == 0 and s.files == () and s.session == 0 and s.calls == 0
        )
    ),
    files_distinct=Invariant(lambda s: len(set(s.files)) == len(s.files)),
    files_numbered_in_order=Invariant(lambda s: s.files == tuple(range(1, len(s.files) + 1))),
    one_session=Invariant(lambda s: implies(s.launches > 0, s.session == 1)),
    fair=Fairness(lambda s: weak_fairness(s.finish())),
    launch_finishes=Property(lambda s: leads_to(s.active, not s.active)),
)
class ResumeSpec(Protocol):
    active: State[bool]
    launches: State[int]
    session: State[int]
    files: State[tuple[int, ...]]
    calls: State[int]

    def launch(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.active and s.launches < 2),
        Action(
            lambda s: (
                prime(s.active) is True
                and prime(s.launches) == s.launches + 1
                and prime(s.session) == 1
                and prime(s.calls) == 0
            )
        ),
        Modifies("active", "launches", "session", "calls"),
    ]: ...

    def call(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.active and s.calls < 2),
        Action(
            lambda s: (
                prime(s.files) == (*s.files, 1 if s.files == () else max(s.files) + 1)
                and prime(s.calls) == s.calls + 1
            )
        ),
        Modifies("files", "calls"),
    ]: ...

    def finish(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.active),
        Action(lambda s: prime(s.active) is False),
        Modifies("active"),
    ]: ...


resume_model = Model(ResumeSpec, check_deadlock=False)
