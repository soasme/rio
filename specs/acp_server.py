"""ACP v1 server (`rio.acp.Server`): initialize-first, single active prompt, cancel, and cleanup.

Models one ACP server managing one session with an optional in-memory Unix socket
MCP broker (zero credentials written to disk):
- `initialize` succeeds once before `session/new` or `session/prompt`.
- At most one prompt is active in the session at a time.
- A cancelled active prompt eventually finishes with `cancelled`.
- Closing the server cancels any active prompt and closes/unlinks the MCP socket.

Expected:
    acp_server_model: PASS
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
    implies,
    leads_to,
    prime,
    spec,
    weak_fairness,
)

TurnState = Literal["idle", "running", "cancelling"]


@spec(
    init=Init(
        lambda s: (
            not s.initialized
            and not s.session_open
            and s.turn == "idle"
            and not s.mcp_socket_open
            and not s.closed
        )
    ),
    session_requires_init=Invariant(lambda s: implies(s.session_open, s.initialized)),
    turn_requires_session=Invariant(lambda s: implies(s.turn != "idle", s.session_open)),
    socket_requires_session=Invariant(
        lambda s: implies(s.mcp_socket_open, s.session_open and not s.closed)
    ),
    closed_cleans_everything=Invariant(
        lambda s: implies(
            s.closed, not s.session_open and s.turn == "idle" and not s.mcp_socket_open
        )
    ),
    fair=Fairness(lambda s: weak_fairness(s.finish_cancel())),
    cancel_finishes=Property(lambda s: leads_to(s.turn == "cancelling", s.turn == "idle")),
)
class AcpServerSpec(Protocol):
    initialized: State[bool]
    session_open: State[bool]
    turn: State[TurnState]
    mcp_socket_open: State[bool]
    closed: State[bool]

    def initialize(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.initialized and not s.closed),
        Action(lambda s: prime(s.initialized) is True),
        Modifies("initialized"),
    ]: ...

    def new_session(
        self, has_mcp: bool
    ) -> Annotated[
        None,
        Requires(lambda s, has_mcp: s.initialized and not s.session_open and not s.closed),
        Action(
            lambda s, has_mcp: (
                prime(s.session_open) is True and prime(s.mcp_socket_open) == has_mcp
            )
        ),
        Modifies("session_open", "mcp_socket_open"),
    ]: ...

    def start_prompt(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.session_open and s.turn == "idle" and not s.closed),
        Action(lambda s: prime(s.turn) == "running"),
        Modifies("turn"),
    ]: ...

    def finish_prompt(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.turn == "running"),
        Action(lambda s: prime(s.turn) == "idle"),
        Modifies("turn"),
    ]: ...

    def cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.turn == "running"),
        Action(lambda s: prime(s.turn) == "cancelling"),
        Modifies("turn"),
    ]: ...

    def finish_cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.turn == "cancelling"),
        Action(lambda s: prime(s.turn) == "idle"),
        Modifies("turn"),
    ]: ...

    def close(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.closed),
        Action(
            lambda s: (
                prime(s.closed) is True
                and prime(s.session_open) is False
                and prime(s.turn) == "idle"
                and prime(s.mcp_socket_open) is False
            )
        ),
        Modifies("closed", "session_open", "turn", "mcp_socket_open"),
    ]: ...


acp_server_model = Model(AcpServerSpec, check_deadlock=False)
