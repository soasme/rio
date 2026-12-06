"""Rio's MCP server (`rio.mcp.serve`): one reply per request, in order.

Messages arrive one at a time. A request (with an id) gets exactly one
response before the next message is read; a notification gets none.

Expected:
    mcp_server_model: PASS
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

Kind = Literal["request", "notification"]


@spec(
    init=Init(lambda s: s.read == 0 and s.replies == () and not s.busy),
    one_reply_per_request=Invariant(
        lambda s: (
            s.replies
            == tuple(i for i in range(s.read - (1 if s.busy else 0)) if s.inbox[i] == "request")
        )
    ),
    busy_only_on_request=Invariant(lambda s: implies(s.busy, s.inbox[s.read - 1] == "request")),
    fair=Fairness(lambda s: weak_fairness(s.reply())),
    request_answered=Property(lambda s: leads_to(s.busy, not s.busy)),
)
class McpServer(Protocol):
    inbox: Constant[tuple[Kind, ...]]
    read: State[int]
    busy: State[bool]
    replies: State[tuple[int, ...]]

    def receive(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.busy and s.read < len(s.inbox)),
        Action(
            lambda s: (
                prime(s.read) == s.read + 1 and prime(s.busy) == (s.inbox[s.read] == "request")
            )
        ),
        Modifies("read", "busy"),
    ]: ...

    def reply(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.busy),
        Action(lambda s: prime(s.busy) is False and prime(s.replies) == (*s.replies, s.read - 1)),
        Modifies("busy", "replies"),
    ]: ...


mcp_server_model = Model(
    McpServer,
    constants={"inbox": ("request", "notification", "request", "request")},
    check_deadlock=False,
)
