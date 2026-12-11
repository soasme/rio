"""rio-web (`make_handler`): no other site can read sessions or steer them.

The token exists only in the printed link and the `SameSite=Strict` cookie, so
a foreign page never has it: its requests carry neither the token nor the cookie,
and a DNS-rebinding page sends its own `Host`. The handler serves a page only
for a loopback `Host` with the token, and steers only when the form also carries
the token. Model-checked over every origin, rebinding, and request shape.

Expected:
    web_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Init,
    Invariant,
    Model,
    Modifies,
    State,
    prime,
    spec,
)

Origin = Literal["user", "foreign"]


def _serves(host_loopback: bool, token: bool) -> bool:
    """`Handler._authorized`."""
    return host_loopback and token


def _steers(host_loopback: bool, cookie: bool, form_token: bool) -> bool:
    """`Handler.do_POST`."""
    return _serves(host_loopback, cookie) and form_token


@spec(
    init=Init(lambda s: s.foreign_reads == 0 and s.foreign_steers == 0 and s.user_reads == 0),
    no_foreign_read=Invariant(lambda s: s.foreign_reads == 0),
    no_foreign_steer=Invariant(lambda s: s.foreign_steers == 0),
)
class WebSpec(Protocol):
    foreign_reads: State[int]
    foreign_steers: State[int]
    user_reads: State[int]

    def get(
        self, origin: Origin, rebinding: bool
    ) -> Annotated[
        None,
        Action(
            lambda s, origin, rebinding: (
                prime(s.foreign_reads)
                == s.foreign_reads
                + (1 if origin == "foreign" and _serves(not rebinding, origin == "user") else 0)
                and prime(s.user_reads)
                == (
                    1
                    if origin == "user" and not rebinding and _serves(True, True)
                    else s.user_reads
                )
            )
        ),
        Modifies("foreign_reads", "user_reads"),
    ]: ...

    def post(
        self, origin: Origin, rebinding: bool
    ) -> Annotated[
        None,
        Action(
            lambda s, origin, rebinding: (
                prime(s.foreign_steers)
                == s.foreign_steers
                + (
                    1
                    if origin == "foreign"
                    and _steers(not rebinding, origin == "user", origin == "user")
                    else 0
                )
            )
        ),
        Modifies("foreign_steers"),
    ]: ...


web_model = Model(
    WebSpec,
    constants={},
    domains={bool: (False, True)},
    check_deadlock=False,
)
