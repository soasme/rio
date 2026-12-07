"""One `rio run`: the agent CLI calls rio's python codemode tool over MCP until it exits.

Models `rio.cli._run` and `rio.cli.launch` with the agent and the MCP server as
one system. Rio writes a launch file (agy's `.agents/mcp_config.json`) over
whatever was there, reports `working`, lets the agent send tool calls that the
server answers, and on exit or interrupt restores the file and reports once more.
The agent's own decisions (which calls, when to stop) are left free.

Expected:
    no_prior_file_model: PASS
    prior_file_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Assume,
    Constant,
    Fairness,
    Init,
    Invariant,
    Model,
    ModelValue,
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

Phase = Literal["idle", "working", "done", "error", "interrupted"]
File = Literal["absent", "mine", "rio"]


class Call(ModelValue):
    """One tools/call request from the agent."""


@spec(
    original_is_users=Assume(lambda s: s.original in ("absent", "mine")),
    init=Init(
        lambda s: (
            s.phase == "idle"
            and s.file == s.original
            and s.pending == frozenset()
            and s.answered == frozenset()
            and s.reports == ()
        )
    ),
    file_restored=Invariant(
        lambda s: implies(s.phase in ("done", "error", "interrupted"), s.file == s.original)
    ),
    rio_file_only_while_working=Invariant(lambda s: implies(s.file == "rio", s.phase == "working")),
    answered_once=Invariant(lambda s: s.pending & s.answered == frozenset()),
    calls_only_while_working=Invariant(
        lambda s: implies(s.phase != "working", s.pending == frozenset())
    ),
    one_status_per_phase=Invariant(
        lambda s: (
            (s.phase == "idle" and s.reports == ())
            or (s.phase == "working" and s.reports == ("working",))
            or (s.phase == "done" and s.reports == ("working", "done"))
            or (s.phase == "error" and s.reports == ("working", "error"))
            or (s.phase == "interrupted" and s.reports == ("working", "idle"))
        )
    ),
    fair=Fairness(lambda s: all(weak_fairness(s.respond(c)) for c in s.calls)),
    every_call_answered_or_run_over=Property(
        lambda s: all(
            leads_to(c in s.pending, c in s.answered or s.phase != "working") for c in s.calls
        )
    ),
)
class AgentRun(Protocol):
    calls: Constant[frozenset[Call]]
    original: Constant[File]
    phase: State[Phase]
    file: State[File]
    pending: State[frozenset[Call]]
    answered: State[frozenset[Call]]
    reports: State[tuple[str, ...]]

    def start(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "idle"),
        Action(
            lambda s: (
                prime(s.phase) == "working"
                and prime(s.file) == "rio"
                and prime(s.reports) == ("working",)
            )
        ),
        Modifies("phase", "file", "reports"),
    ]: ...

    def request(
        self, c: Call
    ) -> Annotated[
        None,
        Requires(lambda s, c: s.phase == "working" and c not in s.pending and c not in s.answered),
        Action(lambda s, c: prime(s.pending) == s.pending | {c}),
        Modifies("pending"),
    ]: ...

    def respond(
        self, c: Call
    ) -> Annotated[
        None,
        Requires(lambda s, c: s.phase == "working" and c in s.pending),
        Action(
            lambda s, c: (
                prime(s.pending) == s.pending - {c} and prime(s.answered) == s.answered | {c}
            )
        ),
        Modifies("pending", "answered"),
    ]: ...

    def agent_exit(
        self, ok: bool
    ) -> Annotated[
        None,
        Requires(lambda s, ok: s.phase == "working"),
        Action(
            lambda s, ok: (
                prime(s.phase) == ("done" if ok else "error")
                and prime(s.file) == s.original
                and prime(s.pending) == frozenset()
                and prime(s.reports) == (*s.reports, "done" if ok else "error")
            )
        ),
        Modifies("phase", "file", "pending", "reports"),
    ]: ...

    def interrupt(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "working"),
        Action(
            lambda s: (
                prime(s.phase) == "interrupted"
                and prime(s.file) == s.original
                and prime(s.pending) == frozenset()
                and prime(s.reports) == (*s.reports, "idle")
            )
        ),
        Modifies("phase", "file", "pending", "reports"),
    ]: ...


CALLS = frozenset({Call("c1"), Call("c2")})

no_prior_file_model = Model(
    AgentRun,
    constants={"calls": CALLS, "original": "absent"},
    domains={Call: CALLS},
    check_deadlock=False,
)
prior_file_model = Model(
    AgentRun,
    constants={"calls": CALLS, "original": "mine"},
    domains={Call: CALLS},
    check_deadlock=False,
)
