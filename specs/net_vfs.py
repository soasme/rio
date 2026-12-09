"""Plan 9 networking (`rio.net.NetManager`, `/rio/net/`):

Models connection allocation (`clone`), `connect` / `announce` / `hangup`,
bounded open-connection cap, cloud metadata target blocking under default
`NetPolicy(allow_metadata=False)`, and server-close cleanup (zero leaked sockets).

Expected:
    net_vfs_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Constant,
    Init,
    Invariant,
    Model,
    Modifies,
    Requires,
    State,
    implies,
    prime,
    spec,
)

ConnState = Literal["closed", "allocated", "announced", "established"]


@spec(
    init=Init(
        lambda s: (
            s.state == "closed"
            and s.open_conns == 0
            and not s.server_closed
            and not s.last_connect_is_metadata
            and not s.last_connect_allowed
        )
    ),
    bounded_conns=Invariant(lambda s: 0 <= s.open_conns <= s.max_conns),
    closed_server_has_no_open_conns=Invariant(
        lambda s: implies(s.server_closed, s.open_conns == 0 and s.state == "closed")
    ),
    metadata_blocked=Invariant(
        lambda s: implies(s.last_connect_is_metadata, not s.last_connect_allowed)
    ),
    active_state_has_conn=Invariant(lambda s: implies(s.state != "closed", s.open_conns >= 1)),
)
class NetVfsSpec(Protocol):
    max_conns: Constant[int]
    state: State[ConnState]
    open_conns: State[int]
    server_closed: State[bool]
    last_connect_is_metadata: State[bool]
    last_connect_allowed: State[bool]

    def clone(
        self,
    ) -> Annotated[
        None,
        Requires(
            lambda s: not s.server_closed and s.state == "closed" and s.open_conns < s.max_conns
        ),
        Action(lambda s: prime(s.state) == "allocated" and prime(s.open_conns) == s.open_conns + 1),
        Modifies("state", "open_conns"),
    ]: ...

    def attempt_connect(
        self, is_metadata: bool
    ) -> Annotated[
        None,
        Requires(lambda s, is_metadata: not s.server_closed and s.state == "allocated"),
        Action(
            lambda s, is_metadata: (
                prime(s.last_connect_is_metadata) == is_metadata
                and prime(s.last_connect_allowed) == (not is_metadata)
                and prime(s.state) == ("established" if not is_metadata else "allocated")
            )
        ),
        Modifies("last_connect_is_metadata", "last_connect_allowed", "state"),
    ]: ...

    def announce(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.server_closed and s.state == "allocated"),
        Action(lambda s: prime(s.state) == "announced"),
        Modifies("state"),
    ]: ...

    def hangup(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.state != "closed" and s.open_conns > 0),
        Action(lambda s: prime(s.state) == "closed" and prime(s.open_conns) == s.open_conns - 1),
        Modifies("state", "open_conns"),
    ]: ...

    def close_server(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.server_closed),
        Action(
            lambda s: (
                prime(s.server_closed) is True
                and prime(s.state) == "closed"
                and prime(s.open_conns) == 0
            )
        ),
        Modifies("server_closed", "state", "open_conns"),
    ]: ...


net_vfs_model = Model(NetVfsSpec, constants={"max_conns": 2}, check_deadlock=False)
