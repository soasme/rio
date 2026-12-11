"""rio-subagents (`rio_subagents.Pool`): one subagent's lifecycle, through the real rules.

Every transition asks the same `may`, `ended`, and `may_start` that `Pool` calls,
so this protocol is the plugin's own decision code, run through every order of
events: settings, `run`, `steer`, `kill`, the runner returning, the ending
message, reading the result, session shutdown, and a failed clone being dropped.

Safety: settings never change after `run`; a steer only reaches a running
subagent; a result is read only after the end; the ending is announced exactly
once and only after the end; a kill or shutdown always ends as `killed`.
Liveness, given that the runner honours its cancel event and the ending
message is sent: a killed or shut-down subagent ends, and every ending is
announced.

Expected:
    subagent_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Protocol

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
    implies,
    leads_to,
    prime,
    spec,
    weak_fairness,
)

from rio_subagents.lifecycle import Phase, ended, may, may_start


@spec(
    init=Init(
        lambda s: (
            s.phase == "open"
            and not s.cancel
            and not s.cancel_before_end
            and s.announced == 0
            and s.late_settings == 0
            and s.bad_steers == 0
            and s.early_results == 0
        )
    ),
    settings_frozen=Invariant(lambda s: s.late_settings == 0),
    steer_only_running=Invariant(lambda s: s.bad_steers == 0),
    result_only_after_end=Invariant(lambda s: s.early_results == 0),
    announced_once=Invariant(lambda s: s.announced <= 1),
    announced_after_end=Invariant(
        lambda s: implies(s.announced == 1, s.phase in ("done", "killed"))
    ),
    cancel_ends_killed=Invariant(
        lambda s: implies(
            s.cancel_before_end and s.phase in ("done", "killed"), s.phase == "killed"
        )
    ),
    fair=Fairness(lambda s: weak_fairness(s.runner_returns()) and weak_fairness(s.announce())),
    kill_ends=Property(lambda s: leads_to(s.phase == "running" and s.cancel, s.phase == "killed")),
    end_announced=Property(lambda s: leads_to(s.phase in ("done", "killed"), s.announced == 1)),
)
class SubagentSpec(Protocol):
    LIMIT: Constant[int]
    MAX_DEPTH: Constant[int]
    phase: State[Phase]
    cancel: State[bool]
    cancel_before_end: State[bool]
    announced: State[int]
    late_settings: State[int]
    bad_steers: State[int]
    early_results: State[int]

    def set(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: may(s.phase, "set")),
        Action(
            lambda s: prime(s.late_settings) == s.late_settings + (0 if s.phase == "open" else 1)
        ),
        Modifies("late_settings"),
    ]: ...

    def run(
        self, running_others: int, parent_depth: int
    ) -> Annotated[
        None,
        Requires(
            lambda s, running_others, parent_depth: (
                may(s.phase, "run")
                and may_start(running_others, s.LIMIT, parent_depth, s.MAX_DEPTH)
            )
        ),
        Action(lambda s, running_others, parent_depth: prime(s.phase) == "running"),
        Modifies("phase"),
    ]: ...

    def steer(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: may(s.phase, "steer")),
        Action(lambda s: prime(s.bad_steers) == s.bad_steers + (0 if s.phase == "running" else 1)),
        Modifies("bad_steers"),
    ]: ...

    def kill(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: may(s.phase, "kill") and not s.cancel),
        Action(
            lambda s: (
                prime(s.cancel) is True
                and prime(s.cancel_before_end) == (s.phase in ("open", "running"))
            )
        ),
        Modifies("cancel", "cancel_before_end"),
    ]: ...

    def shutdown(
        self,
    ) -> Annotated[
        None,
        # Pool.close sets every cancel event, whatever the phase.
        Requires(lambda s: not s.cancel),
        Action(
            lambda s: (
                prime(s.cancel) is True
                and prime(s.cancel_before_end) == (s.phase in ("open", "running"))
            )
        ),
        Modifies("cancel", "cancel_before_end"),
    ]: ...

    def runner_returns(
        self,
    ) -> Annotated[
        None,
        # With cancel set the runner returns promptly; otherwise whenever it finishes.
        Requires(lambda s: s.phase == "running"),
        Action(lambda s: prime(s.phase) == ended(s.cancel)),
        Modifies("phase"),
    ]: ...

    def announce(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ("done", "killed") and s.announced == 0),
        Action(lambda s: prime(s.announced) == s.announced + 1),
        Modifies("announced"),
    ]: ...

    def read_result(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: may(s.phase, "result")),
        Action(
            lambda s: (
                prime(s.early_results)
                == s.early_results + (0 if s.phase in ("done", "killed") else 1)
            )
        ),
        Modifies("early_results"),
    ]: ...

    def drop(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: may(s.phase, "drop")),
        Action(lambda s: prime(s.phase) == "dropped"),
        Modifies("phase"),
    ]: ...


subagent_model = Model(
    SubagentSpec,
    constants={"LIMIT": 2, "MAX_DEPTH": 2},
    domains={int: (0, 1, 2, 3)},
    check_deadlock=False,
)
