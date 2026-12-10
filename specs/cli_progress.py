"""Ephemeral thinking/progress block lifecycle in `rio run` human mode.

Models `rio.cli.progress.ProgressDisplay` + final-text emission:
- Each update erases the previous block before drawing the new height (no line appending).
- Cursor is hidden only while lines are drawn and restored on clear (normal exit or interrupt).
- Final assistant text is printed only after the thinking block is completely erased.

Expected:
    progress_block_model: PASS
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

Phase = Literal["idle", "active", "cleared", "done"]


@spec(
    init=Init(
        lambda s: (
            s.phase == "idle"
            and s.drawn_lines == 0
            and not s.cursor_hidden
            and not s.final_printed
            and not s.footer_printed
        )
    ),
    bounded_height=Invariant(lambda s: 0 <= s.drawn_lines <= s.max_lines),
    cursor_hidden_iff_drawn=Invariant(lambda s: s.cursor_hidden == (s.drawn_lines > 0)),
    cleared_before_final_text=Invariant(
        lambda s: implies(
            s.final_printed or s.footer_printed,
            s.drawn_lines == 0 and not s.cursor_hidden,
        )
    ),
    cleared_leaves_zero_lines=Invariant(
        lambda s: implies(
            s.phase in ("cleared", "done"), s.drawn_lines == 0 and not s.cursor_hidden
        )
    ),
)
class ProgressBlock(Protocol):
    max_lines: Constant[int]
    phase: State[Phase]
    drawn_lines: State[int]
    cursor_hidden: State[bool]
    final_printed: State[bool]
    footer_printed: State[bool]

    def start(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "idle"),
        Action(
            lambda s: (
                prime(s.phase) == "active"
                and prime(s.drawn_lines) == 1
                and prime(s.cursor_hidden) == True  # noqa: E712
            )
        ),
        Modifies("phase", "drawn_lines", "cursor_hidden"),
    ]: ...

    def update(
        self, height: int
    ) -> Annotated[
        None,
        Requires(lambda s, height: s.phase == "active" and 1 <= height <= s.max_lines),
        Action(lambda s, height: prime(s.drawn_lines) == height),
        Modifies("drawn_lines"),
    ]: ...

    def clear(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ("active", "cleared")),
        Action(
            lambda s: (
                prime(s.phase) == "cleared"
                and prime(s.drawn_lines) == 0
                and prime(s.cursor_hidden) == False  # noqa: E712
            )
        ),
        Modifies("phase", "drawn_lines", "cursor_hidden"),
    ]: ...

    def print_final(
        self, with_footer: bool
    ) -> Annotated[
        None,
        Requires(lambda s, with_footer: s.phase == "cleared"),
        Action(
            lambda s, with_footer: (
                prime(s.phase) == "done"
                and prime(s.final_printed) == True  # noqa: E712
                and prime(s.footer_printed) == with_footer
            )
        ),
        Modifies("phase", "final_printed", "footer_printed"),
    ]: ...


progress_block_model = Model(
    ProgressBlock,
    constants={"max_lines": 3},
    domains={int: (1, 2, 3), bool: (False, True)},
    check_deadlock=False,
)
