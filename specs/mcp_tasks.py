"""MCP Tasks client polling (`io.modelcontextprotocol/tasks`, `rio.mcp_client`).

Models `_Connection._await_task` after a server answered `tools/call` with a task:
- The call returns a result only when the remote task `completed` (and in time).
- `input_required` fails fast: rio never answers server requests, so it gives up
  without waiting for the deadline.
- When rio gives up on a non-terminal task (deadline, cancel, `input_required`), it
  sends `tasks/cancel`.
- The call always ends.

Expected:
    mcp_tasks_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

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
    eventually,
    implies,
    leads_to,
    prime,
    spec,
    weak_fairness,
)

Remote = Literal["working", "input_required", "completed", "failed", "cancelled"]
Outcome = Literal["waiting", "result", "error"]


@spec(
    init=Init(
        lambda s: (
            s.remote == "working" and s.outcome == "waiting" and not s.expired and not s.cancel_sent
        )
    ),
    result_only_when_completed=Invariant(
        lambda s: implies(s.outcome == "result", s.remote == "completed")
    ),
    abandoned_task_is_cancelled=Invariant(
        lambda s: implies(
            s.outcome == "error" and s.remote in ("working", "input_required"), s.cancel_sent
        )
    ),
    cancel_only_when_giving_up=Invariant(lambda s: implies(s.cancel_sent, s.outcome == "error")),
    fair=Fairness(lambda s: weak_fairness(s.poll()) and weak_fairness(s.deadline())),
    input_required_fails_fast=Property(
        lambda s: leads_to(s.remote == "input_required" and not s.expired, s.outcome == "error")
    ),
    call_ends=Property(lambda s: eventually(s.outcome != "waiting")),
)
class McpTaskPollSpec(Protocol):
    remote: State[Remote]
    outcome: State[Outcome]
    expired: State[bool]
    cancel_sent: State[bool]

    def server_completes(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.remote == "working"),
        Action(lambda s: prime(s.remote) == "completed"),
        Modifies("remote"),
    ]: ...

    def server_fails(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.remote == "working"),
        Action(lambda s: prime(s.remote) == "failed"),
        Modifies("remote"),
    ]: ...

    def server_needs_input(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.remote == "working"),
        Action(lambda s: prime(s.remote) == "input_required"),
        Modifies("remote"),
    ]: ...

    def server_honours_cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.cancel_sent and s.remote in ("working", "input_required")),
        Action(lambda s: prime(s.remote) == "cancelled"),
        Modifies("remote"),
    ]: ...

    def deadline(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.outcome == "waiting" and not s.expired),
        Action(lambda s: prime(s.expired) is True),
        Modifies("expired"),
    ]: ...

    def poll(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.outcome == "waiting" and (s.expired or s.remote != "working")),
        Action(
            lambda s: (
                prime(s.outcome)
                == ("result" if s.remote == "completed" and not s.expired else "error")
                and prime(s.cancel_sent) == (s.expired or s.remote == "input_required")
            )
        ),
        Modifies("outcome", "cancel_sent"),
    ]: ...


mcp_tasks_model = Model(McpTaskPollSpec, check_deadlock=False)
