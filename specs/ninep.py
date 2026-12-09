"""9P2000 fid lifecycle over OAFS (`rio.ninep.Session`).

A fid is attached or walked (`bound`), opened, read or written, then clunked. Reads
need an open fid; writes need a fid opened for writing. Buffered writes are
dispatched once, by the next read or by clunk, so a freed fid holds no pending write.

Expected:
    ninep_fid_model: PASS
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

Phase = Literal["free", "bound", "open"]


@spec(
    init=Init(
        lambda s: s.phase == "free" and not s.writable and not s.pending and s.dispatches == 0
    ),
    pending_only_when_writable=Invariant(
        lambda s: implies(s.pending, s.phase == "open" and s.writable)
    ),
    clunked_fids_are_freed=Invariant(
        lambda s: implies(s.phase == "free", not s.writable and not s.pending)
    ),
    writable_only_when_open=Invariant(lambda s: implies(s.writable, s.phase == "open")),
    bounded_dispatches=Invariant(lambda s: s.dispatches <= s.max_dispatches),
)
class NinepFid(Protocol):
    max_dispatches: Constant[int]
    phase: State[Phase]
    writable: State[bool]
    pending: State[bool]
    dispatches: State[int]

    def attach_or_walk(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase != "open"),
        Action(lambda s: prime(s.phase) == "bound"),
        Modifies("phase"),
    ]: ...

    def open(
        self, write: bool
    ) -> Annotated[
        None,
        Requires(lambda s, write: s.phase == "bound"),
        Action(lambda s, write: prime(s.phase) == "open" and prime(s.writable) == write),
        Modifies("phase", "writable"),
    ]: ...

    def write(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "open" and s.writable and s.dispatches < s.max_dispatches),
        Action(lambda s: prime(s.pending) is True),
        Modifies("pending"),
    ]: ...

    def read(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "open"),
        Action(
            lambda s: (
                prime(s.pending) is False
                and prime(s.dispatches) == s.dispatches + (1 if s.pending else 0)
            )
        ),
        Modifies("pending", "dispatches"),
    ]: ...

    def clunk(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase != "free"),
        Action(
            lambda s: (
                prime(s.phase) == "free"
                and prime(s.writable) is False
                and prime(s.pending) is False
                and prime(s.dispatches) == s.dispatches + (1 if s.pending else 0)
            )
        ),
        Modifies("phase", "writable", "pending", "dispatches"),
    ]: ...


ninep_fid_model = Model(
    NinepFid,
    constants={"max_dispatches": 2},
    check_deadlock=False,
)
