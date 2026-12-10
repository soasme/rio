"""Live top status bar, ephemeral thinking block, and pluggable CliUi lifecycle in `rio run`.

Models `rio.cli.progress.ProgressDisplay` + `DefaultCliUi` + pluggable `CliUi` protocol:
- Each update erases the previous block before redrawing the top status bar + thinking lines.
- Cursor is hidden only while lines are drawn and restored on clear (normal exit or interrupt).
- On completion, the ephemeral block is erased first, then the finalized status bar header is
  printed on top (if enabled) BEFORE the final assistant text (no footer).
- Custom or default `CliUi` never activates in `--format=json` mode and always pairs `start`
  with a terminal `finish` (normal or interrupted) with no events delivered after finish.

Expected:
    progress_block_model: PASS
    cli_ui_lifecycle_model: PASS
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

Phase = Literal["idle", "active", "cleared", "header_done", "done"]


@spec(
    init=Init(
        lambda s: (
            s.phase == "idle"
            and s.drawn_lines == 0
            and not s.cursor_hidden
            and not s.header_printed
            and not s.final_printed
        )
    ),
    bounded_height=Invariant(lambda s: 0 <= s.drawn_lines <= s.max_lines),
    cursor_hidden_iff_drawn=Invariant(lambda s: s.cursor_hidden == (s.drawn_lines > 0)),
    cleared_before_output=Invariant(
        lambda s: implies(
            s.header_printed or s.final_printed,
            s.drawn_lines == 0 and not s.cursor_hidden,
        )
    ),
    no_header_after_final_text=Invariant(
        lambda s: implies(s.phase == "header_done", not s.final_printed)
    ),
    cleared_leaves_zero_lines=Invariant(
        lambda s: implies(
            s.phase in ("cleared", "header_done", "done"),
            s.drawn_lines == 0 and not s.cursor_hidden,
        )
    ),
)
class ProgressBlock(Protocol):
    max_lines: Constant[int]
    phase: State[Phase]
    drawn_lines: State[int]
    cursor_hidden: State[bool]
    header_printed: State[bool]
    final_printed: State[bool]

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

    def print_status_bar(
        self, enabled: bool
    ) -> Annotated[
        None,
        Requires(lambda s, enabled: s.phase == "cleared"),
        Action(
            lambda s, enabled: (
                prime(s.phase) == "header_done" and prime(s.header_printed) == enabled
            )
        ),
        Modifies("phase", "header_printed"),
    ]: ...

    def print_final(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "header_done"),
        Action(
            lambda s: (
                prime(s.phase) == "done" and prime(s.final_printed) == True  # noqa: E712
            )
        ),
        Modifies("phase", "final_printed"),
    ]: ...


progress_block_model = Model(
    ProgressBlock,
    constants={"max_lines": 3},
    domains={int: (1, 2, 3), bool: (False, True)},
    check_deadlock=False,
)


UiKind = Literal["none", "default", "custom"]
UiPhase = Literal["idle", "running", "finished"]


@spec(
    init=Init(
        lambda s: (
            s.phase == "idle" and s.ui_kind == "none" and s.events_seen == 0 and not s.interrupted
        )
    ),
    json_never_uses_ui=Invariant(
        lambda s: implies(s.is_json, s.ui_kind == "none" and s.phase == "idle")
    ),
    events_only_after_start=Invariant(
        lambda s: implies(s.events_seen > 0, s.ui_kind != "none" and s.phase != "idle")
    ),
    interrupted_implies_finished=Invariant(lambda s: implies(s.interrupted, s.phase == "finished")),
)
class CliUiLifecycle(Protocol):
    is_json: Constant[bool]
    has_custom: Constant[bool]
    phase: State[UiPhase]
    ui_kind: State[UiKind]
    events_seen: State[int]
    interrupted: State[bool]

    def start(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.is_json and s.phase == "idle"),
        Action(
            lambda s: (
                prime(s.phase) == "running"
                and prime(s.ui_kind) == ("custom" if s.has_custom else "default")
            )
        ),
        Modifies("phase", "ui_kind"),
    ]: ...

    def on_event(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.events_seen < 2),
        Action(lambda s: prime(s.events_seen) == s.events_seen + 1),
        Modifies("events_seen"),
    ]: ...

    def finish(
        self, interrupted: bool
    ) -> Annotated[
        None,
        Requires(lambda s, interrupted: s.phase == "running"),
        Action(
            lambda s, interrupted: (
                prime(s.phase) == "finished" and prime(s.interrupted) == interrupted
            )
        ),
        Modifies("phase", "interrupted"),
    ]: ...


cli_ui_lifecycle_model = Model(
    CliUiLifecycle,
    constants={"is_json": False, "has_custom": True},
    domains={bool: (False, True)},
    check_deadlock=False,
)
