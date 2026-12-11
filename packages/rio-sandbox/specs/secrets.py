"""rio-sandbox (`rio_sandbox.proxy._Handler`, `command_env`): secret injection.

A command's environment holds only a secret's placeholder; its host source
variable is removed. The proxy writes the real value only into a request it
decrypted (`CONNECT`, intercepted with the session CA) to a host the secret is
scoped to. Plain HTTP and other hosts carry the placeholder unchanged.

Expected:
    secrets_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Init,
    Invariant,
    Model,
    Modifies,
    Requires,
    State,
    prime,
    spec,
)

Method = Literal["CONNECT", "GET"]


def _injects(method: Method, scoped: bool) -> bool:
    """`_Handler.handle`: intercept only CONNECT to a host with a scoped secret."""
    return method == "CONNECT" and scoped


@spec(
    init=Init(lambda s: not s.started and not s.env_has_value and s.leaks == 0 and s.sent == 0),
    env_holds_placeholder=Invariant(lambda s: not s.env_has_value),
    value_only_to_scoped_tls=Invariant(lambda s: s.leaks == 0),
)
class SecretsSpec(Protocol):
    started: State[bool]
    env_has_value: State[bool]
    leaks: State[int]
    sent: State[int]

    def start(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.started),
        # command_env: NAME = placeholder, env:VAR source popped.
        Action(lambda s: prime(s.started) is True and prime(s.env_has_value) is False),
        Modifies("started", "env_has_value"),
    ]: ...

    def request(
        self, method: Method, scoped: bool
    ) -> Annotated[
        None,
        Requires(lambda s, method, scoped: s.started and s.sent < 3),
        Action(
            lambda s, method, scoped: (
                prime(s.sent) == s.sent + (1 if _injects(method, scoped) else 0)
                and prime(s.leaks)
                == s.leaks
                + (1 if _injects(method, scoped) and not (scoped and method == "CONNECT") else 0)
            )
        ),
        Modifies("sent", "leaks"),
    ]: ...


secrets_model = Model(
    SecretsSpec,
    constants={},
    check_deadlock=False,
)
