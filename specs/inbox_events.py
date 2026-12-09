"""Steering & live MCP event inbox (`rio.inbox`, `rio.mcp_client`, `rio.mcp`):

Models one steering/notification event's lifecycle across human steering,
peer-agent steering, and live MCP server notifications:
- An event cannot be delivered before it is queued.
- Each queued event is piggybacked onto a `python` tool result at most once
  (preventing duplicate delivery spam across turns).
- Acknowledging an event marks it both delivered and acked.
- Closing the MCP server unregisters the active run metadata (`run.json`).
- Event phase lives on disk (Maildir `new/`, `cur/:2,`, `cur/:2,S`), so a
  restarted inbox on the same run dir (one per ACP turn) keeps the phase and
  never re-delivers an event.
- Under weak fairness on `deliver_piggyback`, every queued event is eventually
  delivered to the agent.

Expected:
    inbox_events_model: PASS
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
    implies,
    leads_to,
    prime,
    spec,
    weak_fairness,
)

EventPhase = Literal["empty", "unread", "delivered", "acked"]
EventOrigin = Literal["human", "agent", "mcp"]


@spec(
    init=Init(
        lambda s: s.registered and s.phase == "empty" and s.piggyback_count == 0 and not s.closed
    ),
    piggyback_at_most_once=Invariant(lambda s: s.piggyback_count <= 1),
    delivered_matches_phase=Invariant(
        lambda s: implies(s.piggyback_count > 0, s.phase in ("delivered", "acked"))
    ),
    closed_unregisters=Invariant(lambda s: implies(s.closed, not s.registered)),
    fair=Fairness(lambda s: weak_fairness(s.deliver_piggyback())),
    unread_eventually_delivered=Property(
        lambda s: leads_to(
            s.phase == "unread" and not s.closed,
            s.phase in ("delivered", "acked") or s.closed,
        )
    ),
)
class InboxEventsSpec(Protocol):
    registered: State[bool]
    phase: State[EventPhase]
    piggyback_count: State[int]
    closed: State[bool]

    def enqueue(
        self, origin: EventOrigin
    ) -> Annotated[
        None,
        Requires(lambda s, origin: not s.closed and s.phase == "empty"),
        Action(lambda s, origin: prime(s.phase) == "unread"),
        Modifies("phase"),
    ]: ...

    def deliver_piggyback(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.closed and s.phase == "unread"),
        Action(
            lambda s: (
                prime(s.phase) == "delivered" and prime(s.piggyback_count) == s.piggyback_count + 1
            )
        ),
        Modifies("phase", "piggyback_count"),
    ]: ...

    def ack(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.closed and s.phase in ("unread", "delivered")),
        Action(lambda s: prime(s.phase) == "acked"),
        Modifies("phase"),
    ]: ...

    def close(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.closed),
        Action(lambda s: prime(s.closed) is True and prime(s.registered) is False),
        Modifies("closed", "registered"),
    ]: ...

    def restart(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.closed),
        Action(lambda s: prime(s.closed) is False and prime(s.registered) is True),
        Modifies("closed", "registered"),
    ]: ...


inbox_events_model = Model(InboxEventsSpec, check_deadlock=False)
