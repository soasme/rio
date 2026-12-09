"""ACP v1 server (`rio.acp.Server`): init-first, single active prompt, tool events, and cleanup.

Models one ACP server managing one session with an in-memory `0600` Unix socket
broker (zero credentials written to disk):
- `initialize` succeeds once before `session/new` or `session/prompt`.
- Every open session owns an authenticated broker socket closed on `close()`.
- At most one prompt is active in the session at a time.
- `tool_call` / `tool_call_update` events are forwarded only while a prompt is active.
- A cancelled active prompt eventually finishes with `cancelled`.
- `session/close` cancels any active prompt and releases the session and its socket.
- At the session limit, only an idle session may be evicted.
- Closing the server cancels any active prompt and closes/unlinks the broker socket.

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
            and not s.tool_event_emitted
            and not s.closed
        )
    ),
    session_requires_init=Invariant(lambda s: implies(s.session_open, s.initialized)),
    turn_requires_session=Invariant(lambda s: implies(s.turn != "idle", s.session_open)),
    socket_requires_session=Invariant(
        lambda s: implies(s.mcp_socket_open, s.session_open and not s.closed)
    ),
    tool_event_requires_active_turn=Invariant(
        lambda s: implies(s.tool_event_emitted, s.turn != "idle" and s.mcp_socket_open)
    ),
    closed_cleans_everything=Invariant(
        lambda s: implies(
            s.closed,
            not s.session_open
            and s.turn == "idle"
            and not s.mcp_socket_open
            and not s.tool_event_emitted,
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
    tool_event_emitted: State[bool]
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
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.initialized and not s.session_open and not s.closed),
        Action(lambda s: prime(s.session_open) is True and prime(s.mcp_socket_open) is True),
        Modifies("session_open", "mcp_socket_open"),
    ]: ...

    def start_prompt(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.session_open and s.turn == "idle" and not s.closed),
        Action(lambda s: prime(s.turn) == "running" and prime(s.tool_event_emitted) is False),
        Modifies("turn", "tool_event_emitted"),
    ]: ...

    def emit_tool_event(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.mcp_socket_open and s.turn == "running"),
        Action(lambda s: prime(s.tool_event_emitted) is True),
        Modifies("tool_event_emitted"),
    ]: ...

    def finish_prompt(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.turn == "running"),
        Action(lambda s: prime(s.turn) == "idle" and prime(s.tool_event_emitted) is False),
        Modifies("turn", "tool_event_emitted"),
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
        Action(lambda s: prime(s.turn) == "idle" and prime(s.tool_event_emitted) is False),
        Modifies("turn", "tool_event_emitted"),
    ]: ...

    def close_session(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.session_open and not s.closed),
        Action(
            lambda s: (
                prime(s.session_open) is False
                and prime(s.turn) == "idle"
                and prime(s.mcp_socket_open) is False
                and prime(s.tool_event_emitted) is False
            )
        ),
        Modifies("session_open", "turn", "mcp_socket_open", "tool_event_emitted"),
    ]: ...

    def evict_idle(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.session_open and s.turn == "idle" and not s.closed),
        Action(lambda s: prime(s.session_open) is False and prime(s.mcp_socket_open) is False),
        Modifies("session_open", "mcp_socket_open"),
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
                and prime(s.tool_event_emitted) is False
            )
        ),
        Modifies("closed", "session_open", "turn", "mcp_socket_open", "tool_event_emitted"),
    ]: ...


acp_server_model = Model(AcpServerSpec, check_deadlock=False)
