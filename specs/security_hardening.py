"""Security boundaries (`rio.shellenv`, `rio.mcp_client`, `rio.acp`):

Models three core security invariants:
- Repository `.mcp.json` files are never auto-loaded (`repo_mcp_loaded` stays False).
- Under default `EnvPolicy(drop_secrets=True)`, `/rio/cmd/` subprocesses never
  receive secret environment variables (`*KEY*`, `*SECRET*`, `*TOKEN*`, including
  `RIO_MCP_SOCKET_TOKEN`).
- ACP session MCP credentials stay in memory (never written to disk), and the
  private Unix domain socket only serves specs to callers presenting the valid
  session token.

Expected:
    security_hardening_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Protocol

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


@spec(
    init=Init(
        lambda s: (
            not s.repo_mcp_loaded
            and not s.secrets_on_disk
            and not s.cmd_saw_secret
            and not s.socket_open
            and not s.socket_served
        )
    ),
    repo_mcp_never_loaded=Invariant(lambda s: not s.repo_mcp_loaded),
    no_secrets_on_disk=Invariant(lambda s: not s.secrets_on_disk),
    cmd_never_sees_secrets=Invariant(
        lambda s: implies(s.drop_secrets, not s.cmd_saw_secret)
    ),
    socket_requires_open=Invariant(lambda s: implies(s.socket_served, s.socket_open)),
)
class SecurityBoundarySpec(Protocol):
    drop_secrets: Constant[bool]
    repo_mcp_loaded: State[bool]
    secrets_on_disk: State[bool]
    cmd_saw_secret: State[bool]
    socket_open: State[bool]
    socket_served: State[bool]

    def open_acp_broker(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.socket_open),
        Action(lambda s: prime(s.socket_open) is True and prime(s.secrets_on_disk) is False),
        Modifies("socket_open", "secrets_on_disk"),
    ]: ...

    def fetch_from_broker(
        self, token_valid: bool
    ) -> Annotated[
        None,
        Requires(lambda s, token_valid: s.socket_open),
        Action(
            lambda s, token_valid: prime(s.socket_served)
            == (True if token_valid else s.socket_served)
        ),
        Modifies("socket_served"),
    ]: ...

    def spawn_cmd(
        self,
    ) -> Annotated[
        None,
        Action(lambda s: prime(s.cmd_saw_secret) == (not s.drop_secrets)),
        Modifies("cmd_saw_secret"),
    ]: ...

    def close_broker(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.socket_open),
        Action(lambda s: prime(s.socket_open) is False and prime(s.socket_served) is False),
        Modifies("socket_open", "socket_served"),
    ]: ...


security_hardening_model = Model(
    SecurityBoundarySpec,
    constants={"drop_secrets": True},
    check_deadlock=False,
)
