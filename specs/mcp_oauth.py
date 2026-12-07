"""MCP OAuth Client Credentials (`rio.mcp_oauth`, `rio.mcp_client`): bounded single retry.

An HTTP MCP connection tries once; on HTTP 401 with OAuth configured and not yet
authorized, it discovers metadata, obtains a bearer token, and retries at most
once. A second 401 fails rather than looping.

Expected:
    mcp_oauth_model: PASS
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
    eventually,
    implies,
    prime,
    spec,
    weak_fairness,
)

Phase = Literal["idle", "challenged", "retrying", "ok", "failed"]


@spec(
    init=Init(lambda s: s.phase == "idle" and not s.authorized and s.token_attempts == 0),
    at_most_one_token_attempt=Invariant(lambda s: s.token_attempts <= 1),
    retry_requires_token=Invariant(lambda s: implies(s.phase == "retrying", s.authorized)),
    authorized_matches_attempt=Invariant(lambda s: s.authorized == (s.token_attempts == 1)),
    fair=Fairness(
        lambda s: (
            weak_fairness(s.fetch_token())
            and weak_fairness(s.retry_ok())
            and weak_fairness(s.retry_fail())
        )
    ),
    challenge_resolves=Property(
        lambda s: eventually(s.phase in ("idle", "ok", "failed"))
    ),
)
class McpOAuthSpec(Protocol):
    phase: State[Phase]
    authorized: State[bool]
    token_attempts: State[int]

    def request_ok(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "idle"),
        Action(lambda s: prime(s.phase) == "ok"),
        Modifies("phase"),
    ]: ...

    def challenge_401(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "idle" and not s.authorized),
        Action(lambda s: prime(s.phase) == "challenged"),
        Modifies("phase"),
    ]: ...

    def fetch_token(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "challenged" and not s.authorized),
        Action(
            lambda s: (
                prime(s.authorized) is True
                and prime(s.token_attempts) == s.token_attempts + 1
                and prime(s.phase) == "retrying"
            )
        ),
        Modifies("authorized", "token_attempts", "phase"),
    ]: ...

    def auth_failed(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "challenged" and not s.authorized),
        Action(
            lambda s: (
                prime(s.authorized) is True
                and prime(s.token_attempts) == s.token_attempts + 1
                and prime(s.phase) == "failed"
            )
        ),
        Modifies("authorized", "token_attempts", "phase"),
    ]: ...

    def retry_ok(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "retrying"),
        Action(lambda s: prime(s.phase) == "ok"),
        Modifies("phase"),
    ]: ...

    def retry_fail(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "retrying"),
        Action(lambda s: prime(s.phase) == "failed"),
        Modifies("phase"),
    ]: ...


mcp_oauth_model = Model(McpOAuthSpec, check_deadlock=False)
