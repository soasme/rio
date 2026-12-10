"""Security boundaries (`rio.shellenv`, `rio.mcp_client`, `rio.acp_broker`):

Models core security invariants including adversarial / rejected transitions:
- Repository `.mcp.json` auto-load attempts are rejected; only user, explicit
  `--mcp-config`, and session sources are accepted.
- `/cmd/` subprocesses never receive `RIO_MCP_SOCKET_TOKEN`, and under
  `drop_secrets=True` never receive secret-named environment variables.
- The in-memory ACP Unix socket broker only serves credentials while open and
  only when the caller presents a valid token.

Expected:
    security_hardening_model: PASS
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

ConfigSource = Literal["user", "repo", "explicit", "session"]


@spec(
    init=Init(
        lambda s: (
            s.last_source == "user"
            and not s.last_source_loaded
            and not s.cmd_saw_broker_token
            and not s.cmd_saw_secret
            and s.last_drop_secrets
            and not s.socket_open
            and not s.last_fetch_served
            and not s.last_token_valid
        )
    ),
    repo_source_never_loaded=Invariant(
        lambda s: implies(s.last_source == "repo", not s.last_source_loaded)
    ),
    broker_token_never_leaks_to_cmd=Invariant(lambda s: not s.cmd_saw_broker_token),
    cmd_respects_drop_secrets=Invariant(
        lambda s: implies(s.last_drop_secrets, not s.cmd_saw_secret)
    ),
    broker_requires_open_and_valid_token=Invariant(
        lambda s: implies(s.last_fetch_served, s.socket_open and s.last_token_valid)
    ),
)
class SecurityBoundarySpec(Protocol):
    last_source: State[ConfigSource]
    last_source_loaded: State[bool]
    cmd_saw_broker_token: State[bool]
    cmd_saw_secret: State[bool]
    last_drop_secrets: State[bool]
    socket_open: State[bool]
    last_fetch_served: State[bool]
    last_token_valid: State[bool]

    def attempt_load_mcp(
        self, source: ConfigSource
    ) -> Annotated[
        None,
        Action(
            lambda s, source: (
                prime(s.last_source) == source and prime(s.last_source_loaded) == (source != "repo")
            )
        ),
        Modifies("last_source", "last_source_loaded"),
    ]: ...

    def open_acp_broker(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.socket_open),
        Action(lambda s: prime(s.socket_open) is True),
        Modifies("socket_open"),
    ]: ...

    def fetch_from_broker(
        self, token_valid: bool
    ) -> Annotated[
        None,
        Action(
            lambda s, token_valid: (
                prime(s.last_token_valid) == token_valid
                and prime(s.last_fetch_served) == (s.socket_open and token_valid)
            )
        ),
        Modifies("last_token_valid", "last_fetch_served"),
    ]: ...

    def spawn_cmd(
        self, drop_secrets: bool
    ) -> Annotated[
        None,
        Action(
            lambda s, drop_secrets: (
                prime(s.last_drop_secrets) == drop_secrets
                and prime(s.cmd_saw_secret) == (not drop_secrets)
                and prime(s.cmd_saw_broker_token) is False
            )
        ),
        Modifies("last_drop_secrets", "cmd_saw_secret", "cmd_saw_broker_token"),
    ]: ...

    def close_broker(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.socket_open),
        Action(lambda s: prime(s.socket_open) is False and prime(s.last_fetch_served) is False),
        Modifies("socket_open", "last_fetch_served"),
    ]: ...


security_hardening_model = Model(
    SecurityBoundarySpec,
    check_deadlock=False,
)
