"""External MCP client (`rio.mcp_client.McpClient`): lazy connect and closed-down cleanup.

External servers are only started when codemode calls `mcp_tools` or `mcp_call`.
Unknown servers can never be connected. A server that dies is dropped and reconnected
on its next call. Once `close()` runs, every open connection is closed and no further
connection can be established.

Expected:
    mcp_client_model: PASS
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
    ModelValue,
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


class ServerName(ModelValue):
    """One configured external MCP server name."""


@spec(
    init=Init(lambda s: s.connected == frozenset() and s.called == frozenset() and not s.closed),
    only_known_connected=Invariant(lambda s: s.connected <= s.configured),
    lazy_until_called=Invariant(lambda s: s.connected <= s.called),
    closed_disconnects_all=Invariant(lambda s: implies(s.closed, s.connected == frozenset())),
    fair=Fairness(lambda s: weak_fairness(s.close())),
    eventually_closed=Property(lambda s: eventually(s.closed and s.connected == frozenset())),
)
class McpClientSpec(Protocol):
    configured: Constant[frozenset[ServerName]]
    connected: State[frozenset[ServerName]]
    called: State[frozenset[ServerName]]
    closed: State[bool]

    def call(
        self, name: ServerName
    ) -> Annotated[
        None,
        Requires(lambda s, name: not s.closed and name in s.configured),
        Action(
            lambda s, name: (
                prime(s.called) == s.called | {name} and prime(s.connected) == s.connected | {name}
            )
        ),
        Modifies("called", "connected"),
    ]: ...

    def server_dies(
        self, name: ServerName
    ) -> Annotated[
        None,
        Requires(lambda s, name: not s.closed and name in s.connected),
        Action(lambda s, name: prime(s.connected) == s.connected - {name}),
        Modifies("connected"),
    ]: ...

    def close(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.closed),
        Action(lambda s: prime(s.closed) is True and prime(s.connected) == frozenset()),
        Modifies("closed", "connected"),
    ]: ...


SERVERS = frozenset({ServerName("fs"), ServerName("docs")})

mcp_client_model = Model(
    McpClientSpec,
    constants={"configured": SERVERS},
    domains={ServerName: SERVERS},
    check_deadlock=False,
)
