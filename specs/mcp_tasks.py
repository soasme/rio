"""MCP Tasks extension (`io.modelcontextprotocol/tasks`, `rio.mcp_tasks`).

Models capability-gated task creation and immutable terminal states:
- A task is created only when the client declared `io.modelcontextprotocol/tasks`
  on the request.
- `completed` always carries a result; `failed` always carries an error.
- Once in a terminal state (`completed`, `failed`, `cancelled`), the task never
  transitions again.
- A cancelled working task reaches `cancelled` (or another terminal state).

Expected:
    mcp_tasks_model: PASS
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

Status = Literal["none", "working", "completed", "failed", "cancelled"]


@spec(
    init=Init(
        lambda s: (
            s.status == "none"
            and not s.has_result
            and not s.has_error
            and not s.cancel_requested
        )
    ),
    task_requires_client_cap=Invariant(
        lambda s: implies(s.status != "none", s.client_declared_tasks)
    ),
    completed_has_result=Invariant(lambda s: implies(s.status == "completed", s.has_result)),
    failed_has_error=Invariant(lambda s: implies(s.status == "failed", s.has_error)),
    result_and_error_disjoint=Invariant(lambda s: not (s.has_result and s.has_error)),
    fair=Fairness(lambda s: weak_fairness(s.apply_cancel())),
    cancel_terminates=Property(
        lambda s: leads_to(
            s.cancel_requested,
            s.status in ("completed", "failed", "cancelled"),
        )
    ),
)
class McpTaskSpec(Protocol):
    client_declared_tasks: Constant[bool]
    status: State[Status]
    has_result: State[bool]
    has_error: State[bool]
    cancel_requested: State[bool]

    def create(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.status == "none" and s.client_declared_tasks),
        Action(lambda s: prime(s.status) == "working"),
        Modifies("status"),
    ]: ...

    def complete(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.status == "working" and not s.cancel_requested),
        Action(lambda s: prime(s.status) == "completed" and prime(s.has_result) is True),
        Modifies("status", "has_result"),
    ]: ...

    def fail(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.status == "working" and not s.cancel_requested),
        Action(lambda s: prime(s.status) == "failed" and prime(s.has_error) is True),
        Modifies("status", "has_error"),
    ]: ...

    def request_cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.status == "working" and not s.cancel_requested),
        Action(lambda s: prime(s.cancel_requested) is True),
        Modifies("cancel_requested"),
    ]: ...

    def apply_cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.status == "working" and s.cancel_requested),
        Action(lambda s: prime(s.status) == "cancelled"),
        Modifies("status"),
    ]: ...


mcp_tasks_model = Model(
    McpTaskSpec,
    constants={"client_declared_tasks": True},
    check_deadlock=False,
)
mcp_tasks_without_cap_model = Model(
    McpTaskSpec,
    constants={"client_declared_tasks": False},
    check_deadlock=False,
)
