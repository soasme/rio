"""The subagent lifecycle: what each ``ctl`` verb and read may do in each phase.

``Pool`` asks ``may`` before every verb, ``ended`` decides how a run finishes,
and ``may_start`` enforces the running and nesting limits. The contracts below
are checked by Tanny (``tanny check`` on this file), and
``specs/subagents.py`` drives these same functions through the whole lifecycle.

::

    open ──run──▶ running ──end──▶ done      (runner returned, no kill)
      │              │     └─end──▶ killed    (kill or shutdown, then the runner returned)
      └──drop──▶ dropped                      (a clone whose ctl failed)
"""

from __future__ import annotations

from typing import Annotated, Literal

from temporal_typing import Ensures, Model, Requires

Phase = Literal["open", "running", "done", "killed", "dropped"]
Verb = Literal["set", "run", "steer", "kill", "result", "drop"]
ENDED: tuple[Phase, ...] = ("done", "killed")


def may(
    phase: Phase, verb: Verb
) -> Annotated[
    bool,
    # Settings and run only before the start; nothing at all once dropped.
    Ensures(lambda phase, verb, result: not (result and phase == "dropped")),
    Ensures(
        lambda phase, verb, result: (
            not (result and verb in ("set", "run", "drop")) or phase == "open"
        )
    ),
    # A running subagent is the only one to steer; a result exists only after the end.
    Ensures(lambda phase, verb, result: verb != "steer" or result == (phase == "running")),
    Ensures(
        lambda phase, verb, result: verb != "result" or result == (phase in ("done", "killed"))
    ),
    # An ended subagent accepts nothing but reading its result.
    Ensures(
        lambda phase, verb, result: phase not in ("done", "killed") or result == (verb == "result")
    ),
]:
    """Whether ``verb`` is allowed in ``phase``."""
    if verb in ("set", "run", "drop"):
        return phase == "open"
    if verb == "steer":
        return phase == "running"
    if verb == "kill":
        return phase in ("open", "running")
    return phase in ENDED  # result


def ended(
    cancelled: bool,
) -> Annotated[
    str,
    Ensures(lambda cancelled, result: result == ("killed" if cancelled else "done")),
]:
    """The phase a running subagent ends in once its runner returns."""
    return "killed" if cancelled else "done"


def may_start(
    running: int,
    limit: int,
    parent_depth: int,
    max_depth: int,
) -> Annotated[
    bool,
    Requires(lambda running, limit, parent_depth, max_depth: running >= 0 and parent_depth >= 0),
    Ensures(
        lambda running, limit, parent_depth, max_depth, result: not result or running + 1 <= limit
    ),
    Ensures(
        lambda running, limit, parent_depth, max_depth, result: (
            not result or parent_depth + 1 <= max_depth
        )
    ),
    Ensures(
        lambda running, limit, parent_depth, max_depth, result: (
            result == (running < limit and parent_depth < max_depth)
        )
    ),
]:
    """Whether one more subagent may start under ``running`` and ``parent_depth``."""
    return running < limit and parent_depth < max_depth


# Bounded models for Tanny; the domains cover every phase, verb, and each limit's edge.
may_model = Model(may)
ended_model = Model(ended)
may_start_model = Model(may_start, domains={int: range(0, 4)})
