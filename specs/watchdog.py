"""Run watchdog (`rio.watchdog`, `rio.api.run`, `rio.acp`): no run hangs forever.

Progress is a CLI stdout line or a tool call. While a call runs, the clock is
held at zero, so a call may use the whole timeout the model chose. The watchdog
stops the CLI only when no call is running and the idle limit has passed. A CLI
that makes finitely many more calls (the `calls_left` budget) is eventually stopped.

Expected:
    watchdog_model: PASS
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


@spec(
    init=Init(lambda s: s.idle == 0 and not s.busy and not s.stopped and s.calls_left == 2),
    stop_needs_limit=Invariant(lambda s: implies(s.stopped, s.idle >= s.limit)),
    never_stops_a_call=Invariant(lambda s: implies(s.stopped, not s.busy)),
    busy_holds_clock=Invariant(lambda s: implies(s.busy, s.idle == 0)),
    idle_bounded=Invariant(lambda s: s.idle <= s.limit),
    fair=Fairness(
        lambda s: (
            weak_fairness(s.tick()) and weak_fairness(s.stop()) and weak_fairness(s.end_call())
        )
    ),
    silent_cli_is_stopped=Property(lambda s: leads_to(not s.stopped, s.stopped)),
)
class WatchdogSpec(Protocol):
    limit: Constant[int]
    idle: State[int]
    busy: State[bool]
    stopped: State[bool]
    calls_left: State[int]

    def tick(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.stopped and not s.busy and s.idle < s.limit),
        Action(lambda s: prime(s.idle) == s.idle + 1),
        Modifies("idle"),
    ]: ...

    def start_call(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.stopped and not s.busy and s.idle < s.limit and s.calls_left > 0),
        Action(
            lambda s: (
                prime(s.busy) is True
                and prime(s.idle) == 0
                and prime(s.calls_left) == s.calls_left - 1
            )
        ),
        Modifies("busy", "idle", "calls_left"),
    ]: ...

    def end_call(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.stopped and s.busy),
        Action(lambda s: prime(s.busy) is False and prime(s.idle) == 0),
        Modifies("busy", "idle"),
    ]: ...

    def stop(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.stopped and not s.busy and s.idle >= s.limit),
        Action(lambda s: prime(s.stopped) is True),
        Modifies("stopped"),
    ]: ...


watchdog_model = Model(WatchdogSpec, constants={"limit": 2}, check_deadlock=False)
