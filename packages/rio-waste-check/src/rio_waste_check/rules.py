"""The counters rio-waste-check folds a run's calls through, checked by Tanny."""

from __future__ import annotations

from typing import Annotated

from temporal_typing import Ensures, Model, Requires


def streak(
    prev: int, error: bool
) -> Annotated[
    int,
    Requires(lambda prev, error: prev >= 0),
    Ensures(lambda prev, error, result: result == (prev + 1 if error else 0)),
]:
    """Errors in a row, after one more call."""
    return prev + 1 if error else 0


def unchanged_reads(
    prev: int, read: bool, wrote: bool
) -> Annotated[
    int,
    Requires(lambda prev, read, wrote: prev >= 0),
    Ensures(lambda prev, read, wrote, result: result >= 0),
    Ensures(lambda prev, read, wrote, result: not wrote or result == 0),
    Ensures(lambda prev, read, wrote, result: wrote or result == prev + (1 if read else 0)),
]:
    """Reads of a file since it last changed, after one more call: a write starts over."""
    if wrote:
        return 0
    return prev + 1 if read else prev


streak_model = Model(streak, domains={int: range(0, 4)})
unchanged_reads_model = Model(unchanged_reads, domains={int: range(0, 4)})
