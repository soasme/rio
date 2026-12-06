"""One bash tool call: `rio.tools.bash` runs a command in its own process group.

Time advances one second per tick. The command may exit by itself at any tick;
when the timeout is reached, rio kills the whole group. Either way the call
ends with no live process left and a status line for the agent.

Expected:
    bash_call_model: PASS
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

Phase = Literal["running", "exited", "killed"]


@spec(
    init=Init(lambda s: s.phase == "running" and s.elapsed == 0 and s.group_alive),
    bounded=Invariant(lambda s: 0 <= s.elapsed <= s.timeout),
    killed_at_timeout=Invariant(lambda s: implies(s.phase == "killed", s.elapsed == s.timeout)),
    no_orphans=Invariant(lambda s: implies(s.phase != "running", not s.group_alive)),
    fair=Fairness(lambda s: weak_fairness(s.tick()) and weak_fairness(s.kill())),
    call_ends=Property(lambda s: eventually(s.phase != "running")),
)
class BashCall(Protocol):
    timeout: Constant[int]
    phase: State[Phase]
    elapsed: State[int]
    group_alive: State[bool]

    def tick(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.elapsed < s.timeout),
        Action(lambda s: prime(s.elapsed) == s.elapsed + 1),
        Modifies("elapsed"),
    ]: ...

    def exit(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.elapsed < s.timeout),
        Action(lambda s: prime(s.phase) == "exited" and prime(s.group_alive) is False),
        Modifies("phase", "group_alive"),
    ]: ...

    def kill(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.elapsed == s.timeout),
        Action(lambda s: prime(s.phase) == "killed" and prime(s.group_alive) is False),
        Modifies("phase", "group_alive"),
    ]: ...


bash_call_model = Model(BashCall, constants={"timeout": 3}, check_deadlock=False)
