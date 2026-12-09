"""MCP Skills extension (`io.modelcontextprotocol/skills`, `rio.mcp_skills`, `rio.mcp_client`).

Models capability gating and manifest digest verification:
- A client never calls `skills/list` or `skills/get` unless the server declared
  `io.modelcontextprotocol/skills`.
- A client never calls `resources/directory/read` unless the server also declared
  `directoryRead: true`.
- A skill file read is accepted only when its byte size and SHA-256 digest both
  match the held manifest; truncated, padded, or tampered bytes are rejected.

Expected:
    mcp_skills_full_model: PASS
    mcp_skills_no_dir_model: PASS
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

ReadOutcome = Literal["none", "accepted", "rejected"]


@spec(
    init=Init(
        lambda s: (
            not s.listed
            and not s.dir_read
            and s.outcome == "none"
            and not s.digest_verified
            and not s.size_verified
        )
    ),
    list_requires_cap=Invariant(lambda s: implies(s.listed, s.server_skills)),
    dir_requires_cap=Invariant(lambda s: implies(s.dir_read, s.server_dir_read)),
    accepted_requires_verified_digest_and_size=Invariant(
        lambda s: implies(s.outcome == "accepted", s.digest_verified and s.size_verified)
    ),
)
class McpSkillsSpec(Protocol):
    server_skills: Constant[bool]
    server_dir_read: Constant[bool]
    listed: State[bool]
    dir_read: State[bool]
    digest_verified: State[bool]
    size_verified: State[bool]
    outcome: State[ReadOutcome]

    def list_skills(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.server_skills and not s.listed),
        Action(lambda s: prime(s.listed) is True),
        Modifies("listed"),
    ]: ...

    def read_directory(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.server_skills and s.server_dir_read and not s.dir_read),
        Action(lambda s: prime(s.dir_read) is True),
        Modifies("dir_read"),
    ]: ...

    def read_skill(
        self, digest_matches: bool, size_matches: bool
    ) -> Annotated[
        None,
        Requires(
            lambda s, digest_matches, size_matches: (
                s.server_skills and s.listed and s.outcome == "none"
            )
        ),
        Action(
            lambda s, digest_matches, size_matches: (
                prime(s.digest_verified) == digest_matches
                and prime(s.size_verified) == size_matches
                and prime(s.outcome)
                == ("accepted" if digest_matches and size_matches else "rejected")
            )
        ),
        Modifies("digest_verified", "size_verified", "outcome"),
    ]: ...


mcp_skills_full_model = Model(
    McpSkillsSpec,
    constants={"server_skills": True, "server_dir_read": True},
    check_deadlock=False,
)
mcp_skills_no_dir_model = Model(
    McpSkillsSpec,
    constants={"server_skills": True, "server_dir_read": False},
    check_deadlock=False,
)
