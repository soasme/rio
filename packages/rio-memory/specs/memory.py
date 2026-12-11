"""rio-memory (`rio_memory.write_note`): bounded project notes.

A write replaces a note or, when empty, deletes it; a new note is refused once
the project holds `MAX_NOTES`. So the note count never exceeds the limit and a
delete always frees a slot.

Expected:
    memory_model: PASS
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
    prime,
    spec,
)


@spec(
    init=Init(lambda s: s.a is False and s.b is False and s.c is False),
    bounded=Invariant(lambda s: (1 if s.a else 0) + (1 if s.b else 0) + (1 if s.c else 0) <= s.MAX),
)
class MemorySpec(Protocol):
    MAX: Constant[int]
    a: State[bool]
    b: State[bool]
    c: State[bool]

    def save_a(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.a or (1 if s.b else 0) + (1 if s.c else 0) < s.MAX),
        Action(lambda s: prime(s.a) is True),
        Modifies("a"),
    ]: ...

    def save_b(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.b or (1 if s.a else 0) + (1 if s.c else 0) < s.MAX),
        Action(lambda s: prime(s.b) is True),
        Modifies("b"),
    ]: ...

    def save_c(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.c or (1 if s.a else 0) + (1 if s.b else 0) < s.MAX),
        Action(lambda s: prime(s.c) is True),
        Modifies("c"),
    ]: ...

    def delete(
        self, which: int
    ) -> Annotated[
        None,
        Action(
            lambda s, which: (
                prime(s.a) == (s.a and which != 0)
                and prime(s.b) == (s.b and which != 1)
                and prime(s.c) == (s.c and which != 2)
            )
        ),
        Modifies("a", "b", "c"),
    ]: ...


memory_model = Model(
    MemorySpec,
    constants={"MAX": 2},
    domains={int: (0, 1, 2)},
    check_deadlock=False,
)
