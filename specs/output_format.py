"""Output format streaming (`--format=json|compact`) during `rio run`.

Models NDJSON output emission for `rio run` in `compact` vs `json` mode:
- In `json` mode, every stdout line is either a streamed JSON object from the agent CLI
  (or wrapped `rio.stdout`), followed by exactly one terminal `rio.run` summary on exit
  (or one `rio.error` on launch failure), with no `Run:` line written to stderr.
- In `compact` mode, Rio never injects `rio.run` or `rio.error` JSON records on stdout
  and writes `Run:` on stderr once the agent exits.

Expected:
    json_format_model: PASS
    compact_format_model: PASS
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

OutputFormat = Literal["compact", "json"]
Phase = Literal["idle", "running", "done", "error", "interrupted"]


@spec(
    init=Init(
        lambda s: (
            s.phase == "idle"
            and s.streamed_events == 0
            and s.json_summaries == 0
            and s.json_errors == 0
            and s.stderr_run_lines == 0
        )
    ),
    json_summary_once_on_exit=Invariant(
        lambda s: implies(
            s.fmt == "json" and s.phase == "done",
            s.json_summaries == 1 and s.json_errors == 0 and s.stderr_run_lines == 0,
        )
    ),
    json_error_once_on_launch_error=Invariant(
        lambda s: implies(
            s.fmt == "json" and s.phase == "error",
            s.json_errors == 1 and s.json_summaries == 0 and s.stderr_run_lines == 0,
        )
    ),
    no_json_records_in_compact=Invariant(
        lambda s: implies(
            s.fmt == "compact",
            s.json_summaries == 0 and s.json_errors == 0,
        )
    ),
    compact_stderr_run_line_on_exit=Invariant(
        lambda s: implies(
            s.fmt == "compact" and s.phase == "done",
            s.stderr_run_lines == 1,
        )
    ),
    no_summary_while_running=Invariant(
        lambda s: implies(
            s.phase in ("idle", "running", "interrupted"),
            s.json_summaries == 0 and s.json_errors == 0 and s.stderr_run_lines == 0,
        )
    ),
    bounded_events=Invariant(lambda s: 0 <= s.streamed_events <= s.max_events),
)
class OutputFormatRun(Protocol):
    fmt: Constant[OutputFormat]
    max_events: Constant[int]
    phase: State[Phase]
    streamed_events: State[int]
    json_summaries: State[int]
    json_errors: State[int]
    stderr_run_lines: State[int]

    def start(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "idle"),
        Action(lambda s: prime(s.phase) == "running"),
        Modifies("phase"),
    ]: ...

    def launch_fail(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "idle"),
        Action(
            lambda s: (
                prime(s.phase) == "error" and prime(s.json_errors) == (1 if s.fmt == "json" else 0)
            )
        ),
        Modifies("phase", "json_errors"),
    ]: ...

    def emit_agent_line(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.streamed_events < s.max_events),
        Action(lambda s: prime(s.streamed_events) == s.streamed_events + 1),
        Modifies("streamed_events"),
    ]: ...

    def finish(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running"),
        Action(
            lambda s: (
                prime(s.phase) == "done"
                and prime(s.json_summaries) == (1 if s.fmt == "json" else 0)
                and prime(s.stderr_run_lines) == (1 if s.fmt == "compact" else 0)
            )
        ),
        Modifies("phase", "json_summaries", "stderr_run_lines"),
    ]: ...

    def interrupt(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running"),
        Action(lambda s: prime(s.phase) == "interrupted"),
        Modifies("phase"),
    ]: ...


json_format_model = Model(
    OutputFormatRun,
    constants={"fmt": "json", "max_events": 2},
    check_deadlock=False,
)
compact_format_model = Model(
    OutputFormatRun,
    constants={"fmt": "compact", "max_events": 2},
    check_deadlock=False,
)
