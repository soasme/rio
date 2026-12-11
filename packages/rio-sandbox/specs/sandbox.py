"""rio-sandbox (`rio_sandbox.command_argv`, `rio_sandbox.policy`): fail-closed /cmd sandbox.

A command starts only inside an OS sandbox; without one it is refused, never run
bare. Inside, a write lands only in an allowed path that is not a denied path, a
denied path is never read, and with `net` denied no connection opens.

Expected:
    sandbox_model: PASS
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
    implies,
    prime,
    spec,
)

Path = Literal["workspace", "tmp", "home", "secret"]
Net = Literal["allow", "deny"]


def _writable(path: Path) -> bool:
    return path == "workspace" or path == "tmp"


@spec(
    init=Init(
        lambda s: (
            not s.tool
            and s.net == "allow"
            and not s.started
            and s.wrote_outside == 0
            and s.read_secret == 0
            and s.denied_connects == 0
        )
    ),
    writes_stay_inside=Invariant(lambda s: s.wrote_outside == 0),
    secrets_unread=Invariant(lambda s: s.read_secret == 0),
    net_deny_holds=Invariant(lambda s: s.denied_connects == 0),
    started_means_tool=Invariant(lambda s: implies(s.started, s.tool)),
)
class SandboxSpec(Protocol):
    tool: State[bool]
    net: State[Net]
    started: State[bool]
    wrote_outside: State[int]
    read_secret: State[int]
    denied_connects: State[int]

    def configure(
        self, tool: bool, net: Net
    ) -> Annotated[
        None,
        Requires(lambda s, tool, net: not s.started),
        Action(lambda s, tool, net: prime(s.tool) == tool and prime(s.net) == net),
        Modifies("tool", "net"),
    ]: ...

    def start(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.started and s.tool),
        Action(lambda s: prime(s.started) is True),
        Modifies("started"),
    ]: ...

    def write(
        self, path: Path
    ) -> Annotated[
        None,
        Requires(lambda s, path: s.started and _writable(path)),
        Action(
            lambda s, path: (
                prime(s.wrote_outside) == s.wrote_outside + (0 if _writable(path) else 1)
            )
        ),
        Modifies("wrote_outside"),
    ]: ...

    def read(
        self, path: Path
    ) -> Annotated[
        None,
        Requires(lambda s, path: s.started and path != "secret"),
        Action(
            lambda s, path: prime(s.read_secret) == s.read_secret + (1 if path == "secret" else 0)
        ),
        Modifies("read_secret"),
    ]: ...

    def connect(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.started and s.net == "allow"),
        Action(
            lambda s: prime(s.denied_connects) == s.denied_connects + (1 if s.net == "deny" else 0)
        ),
        Modifies("denied_connects"),
    ]: ...


sandbox_model = Model(
    SandboxSpec,
    constants={},
    check_deadlock=False,
)
