"""Run meter (`rio.meter.Meter`): each model message is counted once.

Agent CLIs repeat one message's usage on several stream events (one per content
block). The meter reads the events in order and adds a message's tokens only the
first time its id appears, so the total never double-counts and never goes down,
and every event is eventually read.

Expected:
    meter_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Protocol

from temporal_typing import (
    Action,
    Constant,
    Fairness,
    Init,
    Invariant,
    Model,
    Modifies,
    Property,
    Requires,
    State,
    eventually,
    prime,
    spec,
    weak_fairness,
)


def _first_seen_total(ids: tuple[str, ...], sizes: tuple[int, ...], n: int) -> int:
    return sum(sizes[i] for i in range(n) if ids[i] not in ids[:i])


@spec(
    init=Init(lambda s: s.read == 0 and s.seen == () and s.tokens == 0),
    counted_once=Invariant(lambda s: s.tokens == _first_seen_total(s.ids, s.sizes, s.read)),
    seen_are_distinct=Invariant(lambda s: len(set(s.seen)) == len(s.seen)),
    fair=Fairness(lambda s: weak_fairness(s.ingest())),
    all_events_read=Property(lambda s: eventually(s.read == len(s.ids))),
)
class MeterSpec(Protocol):
    ids: Constant[tuple[str, ...]]
    sizes: Constant[tuple[int, ...]]
    read: State[int]
    seen: State[tuple[str, ...]]
    tokens: State[int]

    def ingest(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.read < len(s.ids)),
        Action(
            lambda s: (
                prime(s.read) == s.read + 1
                and prime(s.seen)
                == (s.seen if s.ids[s.read] in s.seen else (*s.seen, s.ids[s.read]))
                and prime(s.tokens)
                == (s.tokens if s.ids[s.read] in s.seen else s.tokens + s.sizes[s.read])
            )
        ),
        Modifies("read", "seen", "tokens"),
    ]: ...


meter_model = Model(
    MeterSpec,
    constants={"ids": ("m1", "m1", "m2", "m1", "m3"), "sizes": (60, 60, 30, 60, 5)},
    check_deadlock=False,
)
