"""Example Rio extension: replace the entire human-mode CLI UI for ``rio run``.

Load with:
    rio run -e examples/extensions/custom_ui.py "Summarize this repository"
"""

from __future__ import annotations

import sys
from typing import Any, TextIO

from rio.cli.progress import format_cost, format_duration, format_tokens
from rio.extensions import (
    CliUiProvider,
    ExtensionAPI,
    ExtensionContext,
    RunUiFinish,
    RunUiStart,
)


class MinimalCliUi:
    """Minimal custom CLI UI showing event counts and a compact metrics line."""

    def __init__(self) -> None:
        self._stream: TextIO = sys.stderr
        self._events = 0

    def start(self, info: RunUiStart) -> None:
        self._stream = info.stream
        self._stream.write(f"[{info.agent}] starting...\n")
        self._stream.flush()

    def on_event(self, event: dict[str, Any]) -> None:
        self._events += 1

    def finish(self, info: RunUiFinish) -> None:
        if info.interrupted:
            self._stream.write(f"[{info.agent}] interrupted after {self._events} events\n")
            self._stream.flush()
            return
        if info.text:
            print(info.text.rstrip("\n"))
        tokens = format_tokens(info.usage)
        cost = format_cost(info.usage, model=info.model)
        dur = format_duration(info.wall_duration_s, info.api_duration_s)
        self._stream.write(f"[{info.agent}] {self._events} events | {tokens} | {cost} | {dur}\n")
        self._stream.flush()


def setup(rio: ExtensionAPI) -> None:
    def create_ui(_info: RunUiStart, _ctx: ExtensionContext) -> MinimalCliUi:
        return MinimalCliUi()

    rio.register_ui(
        CliUiProvider(
            name="minimal-ui",
            create=create_ui,
            description="Minimal single-line status + metrics summary UI",
        )
    )
