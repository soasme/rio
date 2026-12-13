"""rio-web (`WebServer`): no other site reads or acts, and one session runs one turn.

Every decision comes from `rio_web.policy`, the functions the handler calls.

Access: the token exists only in the printed link and the `HttpOnly`,
`SameSite=Strict` cookie. A foreign page has neither; a DNS-rebinding page has
the browser's cookie jar for its own name only and sends its own `Host` and
`Origin`. Over every origin, rebinding, and request shape, no foreign request
reads a session or sends, steers, or stops a run.

Turns: two tabs (or a tab and a retry) send to the same session in any order
while its agent starts, comes up, and finishes. `route` and the claim happen
under one lock, so at most one turn runs per session and a message never goes
to an agent that is not up; the claim is always released once the turn ends.

Expected:
    access_model: PASS
    turns_model: PASS
    workspace_model: PASS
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
    leads_to,
    prime,
    spec,
    weak_fairness,
)

from rio_web.policy import in_workspace, may_post, route, serves

Origin = Literal["user", "foreign"]


@spec(
    init=Init(lambda s: s.foreign_reads == 0 and s.foreign_posts == 0 and s.user_posts == 0),
    no_foreign_read=Invariant(lambda s: s.foreign_reads == 0),
    no_foreign_post=Invariant(lambda s: s.foreign_posts == 0),
)
class AccessSpec(Protocol):
    foreign_reads: State[int]
    foreign_posts: State[int]
    user_posts: State[int]

    def get(
        self, origin: Origin, rebinding: bool
    ) -> Annotated[
        None,
        # Only the user's browser holds the cookie for the loopback name.
        Action(
            lambda s, origin, rebinding: (
                prime(s.foreign_reads)
                == s.foreign_reads
                + (1 if origin == "foreign" and serves(not rebinding, origin == "user") else 0)
            )
        ),
        Modifies("foreign_reads"),
    ]: ...

    def post(
        self, origin: Origin, rebinding: bool, forged_header: bool
    ) -> Annotated[
        None,
        # A foreign page may set any header it likes, but not to a token it never saw;
        # its Origin is its own, and a rebinding page's Origin and Host are its own name.
        Action(
            lambda s, origin, rebinding, forged_header: (
                prime(s.foreign_posts)
                == s.foreign_posts
                + (
                    1
                    if origin == "foreign"
                    and may_post(not rebinding, origin == "user", False, origin == "user")
                    else 0
                )
                and prime(s.user_posts)
                == (
                    1
                    if origin == "user" and may_post(not rebinding, True, True, True)
                    else s.user_posts
                )
            )
        ),
        Modifies("foreign_posts", "user_posts"),
    ]: ...


Agent = Literal["idle", "starting", "up"]


@spec(
    init=Init(
        lambda s: (
            s.agent == "idle" and not s.claimed and s.turns == 0 and s.lost == 0 and s.sent == 0
        )
    ),
    one_turn=Invariant(lambda s: s.turns <= 1),
    claim_matches_turn=Invariant(lambda s: s.claimed == (s.turns == 1)),
    nothing_lost=Invariant(lambda s: s.lost == 0),
    fair=Fairness(lambda s: weak_fairness(s.agent_up()) and weak_fairness(s.turn_ends())),
    claim_released=Property(lambda s: leads_to(s.claimed, not s.claimed)),
)
class TurnsSpec(Protocol):
    # One session. `agent`: no process, a turn's process starting (inbox not yet
    # read), or up. A run started elsewhere is `up` without a claim.
    agent: State[Agent]
    claimed: State[bool]
    turns: State[int]
    lost: State[int]
    sent: State[int]

    def send(
        self,
    ) -> Annotated[
        None,
        # `WebServer.send`: route and claim in one step. A steer reaches the inbox only
        # when the agent is up; a steer to an agent that is not up would be lost.
        Requires(lambda s: s.sent < 3),
        Action(
            lambda s: (
                prime(s.sent) == s.sent + 1
                and prime(s.claimed) == (s.claimed or route(s.agent == "up", s.claimed) == "start")
                and prime(s.turns)
                == s.turns + (1 if route(s.agent == "up", s.claimed) == "start" else 0)
                and prime(s.agent)
                == ("starting" if route(s.agent == "up", s.claimed) == "start" else s.agent)
                and prime(s.lost)
                == s.lost
                + (1 if route(s.agent == "up", s.claimed) == "steer" and s.agent != "up" else 0)
            )
        ),
        Modifies("sent", "claimed", "turns", "agent", "lost"),
    ]: ...

    def agent_up(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.agent == "starting"),
        Action(lambda s: prime(s.agent) == "up"),
        Modifies("agent"),
    ]: ...

    def turn_ends(
        self,
    ) -> Annotated[
        None,
        # `WebServer._turn`'s `finally`: the runner returned (done, failed, or stopped).
        Requires(lambda s: s.claimed and s.agent == "up"),
        Action(
            lambda s: prime(s.agent) == "idle" and prime(s.claimed) is False and prime(s.turns) == 0
        ),
        Modifies("agent", "claimed", "turns"),
    ]: ...


@spec(
    init=Init(lambda s: s.other_dir_access == 0 and s.same_dir_access == 0),
    no_other_dir_access=Invariant(lambda s: s.other_dir_access == 0),
)
class WorkspaceSpec(Protocol):
    """Sessions from other directories are never listed, streamed, diffed, or sent to.

    Only sessions whose ``cwd`` matches this server's workspace (or runs claimed by
    this server, which always start in its workspace) pass ``in_workspace``.
    """

    other_dir_access: State[int]
    same_dir_access: State[int]

    def access(
        self, same_cwd: bool, claimed: bool
    ) -> Annotated[
        None,
        # A session from another directory is never claimed by this server.
        Requires(lambda s, same_cwd, claimed: not claimed or same_cwd),
        Action(
            lambda s, same_cwd, claimed: (
                prime(s.other_dir_access)
                == s.other_dir_access
                + (1 if not same_cwd and in_workspace(same_cwd, claimed) else 0)
                and prime(s.same_dir_access)
                == (1 if same_cwd and in_workspace(same_cwd, claimed) else s.same_dir_access)
            )
        ),
        Modifies("other_dir_access", "same_dir_access"),
    ]: ...


access_model = Model(AccessSpec, check_deadlock=False)
turns_model = Model(TurnsSpec, check_deadlock=False)
workspace_model = Model(WorkspaceSpec, check_deadlock=False)
