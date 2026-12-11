"""Streaming `/cmd/n` into the inbox (`rio.cmd.CmdManager`, `ctl notify`).

With `notify`, the watcher pushes output events while the command runs and one
`end` event after it exits. No output event follows `end`, `end` comes only
after the exit and at most once, and a notifying command that exits eventually
gets its `end` event.

Expected:
    cmd_notify_model: PASS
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
            not s.notify and not s.exited and s.ends == 0 and s.after_end == 0 and s.pending == 0
        )
    ),
    end_once=Invariant(lambda s: s.ends <= 1),
    end_after_exit=Invariant(lambda s: implies(s.ends == 1, s.exited)),
    no_output_after_end=Invariant(lambda s: s.after_end == 0),
    end_flushes_output=Invariant(lambda s: implies(s.ends == 1, s.pending == 0)),
    fair=Fairness(lambda s: weak_fairness(s.flush()) and weak_fairness(s.push_end())),
    exit_is_reported=Property(lambda s: leads_to(s.notify and s.exited, s.ends == 1)),
)
class CmdNotifySpec(Protocol):
    notify: State[bool]
    exited: State[bool]
    pending: State[int]
    ends: State[int]
    after_end: State[int]

    def enable(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.notify and not s.exited),
        Action(lambda s: prime(s.notify) is True),
        Modifies("notify"),
    ]: ...

    def write_line(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.exited and s.pending < 2),
        Action(lambda s: prime(s.pending) == s.pending + 1),
        Modifies("pending"),
    ]: ...

    def exit(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.exited),
        Action(lambda s: prime(s.exited) is True),
        Modifies("exited"),
    ]: ...

    def flush(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.notify and s.pending > 0 and s.ends == 0),
        Action(
            lambda s: (
                prime(s.pending) == 0
                and prime(s.after_end) == s.after_end + (1 if s.ends > 0 else 0)
            )
        ),
        Modifies("pending", "after_end"),
    ]: ...

    def push_end(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.notify and s.exited and s.pending == 0 and s.ends == 0),
        Action(lambda s: prime(s.ends) == 1),
        Modifies("ends"),
    ]: ...


cmd_notify_model = Model(CmdNotifySpec, check_deadlock=False)
