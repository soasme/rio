"""Inferno cmd(3) command lifecycle (`rio.cmd.CmdManager`, `/cmd/`).

Models `exec` written to `/cmd/n/ctl` running until exit, timeout kill, a `kill`
ctl message, or server shutdown. Proves no orphan process groups survive a
terminal state or close, and every running command terminates.

Expected:
    cmd_jobs_model: PASS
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
    implies,
    leads_to,
    prime,
    spec,
    weak_fairness,
)

Phase = Literal["none", "running", "exited", "killed", "cancelled"]
ACTIVE_PHASES = ("running",)


@spec(
    init=Init(
        lambda s: (
            s.phase == "none"
            and s.elapsed == 0
            and not s.group_alive
            and not s.cancel_requested
            and not s.server_closed
        )
    ),
    bounded_elapsed=Invariant(lambda s: 0 <= s.elapsed <= s.timeout),
    killed_at_timeout=Invariant(lambda s: implies(s.phase == "killed", s.elapsed == s.timeout)),
    no_orphans=Invariant(lambda s: implies(s.phase not in ACTIVE_PHASES, not s.group_alive)),
    closed_kills_all=Invariant(lambda s: implies(s.server_closed, not s.group_alive)),
    fair=Fairness(
        lambda s: (
            weak_fairness(s.tick())
            and weak_fairness(s.timeout_kill())
            and weak_fairness(s.apply_cancel())
        )
    ),
    active_terminates=Property(
        lambda s: leads_to(s.phase in ACTIVE_PHASES, s.phase in ("exited", "killed", "cancelled"))
    ),
)
class CmdJobSpec(Protocol):
    timeout: Constant[int]
    phase: State[Phase]
    elapsed: State[int]
    group_alive: State[bool]
    cancel_requested: State[bool]
    server_closed: State[bool]

    def exec(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "none" and not s.server_closed),
        Action(lambda s: prime(s.phase) == "running" and prime(s.group_alive) is True),
        Modifies("phase", "group_alive"),
    ]: ...

    def tick(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ACTIVE_PHASES and s.elapsed < s.timeout),
        Action(lambda s: prime(s.elapsed) == s.elapsed + 1),
        Modifies("elapsed"),
    ]: ...

    def finish(
        self,
    ) -> Annotated[
        None,
        Requires(
            lambda s: s.phase == "running" and s.elapsed < s.timeout and not s.cancel_requested
        ),
        Action(lambda s: prime(s.phase) == "exited" and prime(s.group_alive) is False),
        Modifies("phase", "group_alive"),
    ]: ...

    def timeout_kill(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ACTIVE_PHASES and s.elapsed == s.timeout),
        Action(lambda s: prime(s.phase) == "killed" and prime(s.group_alive) is False),
        Modifies("phase", "group_alive"),
    ]: ...

    def request_cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ACTIVE_PHASES and not s.cancel_requested),
        Action(lambda s: prime(s.cancel_requested) is True),
        Modifies("cancel_requested"),
    ]: ...

    def apply_cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ACTIVE_PHASES and s.cancel_requested),
        Action(lambda s: prime(s.phase) == "cancelled" and prime(s.group_alive) is False),
        Modifies("phase", "group_alive"),
    ]: ...

    def close_server(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.server_closed),
        Action(
            lambda s: (
                prime(s.server_closed) is True
                and prime(s.group_alive) is False
                and prime(s.phase) == ("cancelled" if s.phase in ACTIVE_PHASES else s.phase)
            )
        ),
        Modifies("server_closed", "group_alive", "phase"),
    ]: ...


cmd_jobs_model = Model(CmdJobSpec, constants={"timeout": 3}, check_deadlock=False)
