"""Stop an agent CLI that makes no progress, so a run never hangs until restarted.

Progress is a line on the CLI's stdout or a tool call: ``rio mcp`` keeps one file
in ``<run_dir>/busy/`` while each call runs. A call may run as long as the model
asked; the clock starts again when it ends. With no progress for ``idle_s``
seconds, the watchdog sets the launcher's cancel event.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path

from rio._util import ensure_private_dir, load_user_config

BUSY_DIR = "busy"
DEFAULT_IDLE_S = 1800
STALL_EXIT_CODE = 124
_POLL_S = 0.2


def load_idle_s(home: Path | None = None) -> int:
    """``watchdog_idle_s`` from ``config.json``; ``0`` turns the watchdog off."""
    raw = load_user_config(home).get("watchdog_idle_s", DEFAULT_IDLE_S)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return DEFAULT_IDLE_S


def should_stop(busy: bool, idle_s: float, limit_s: float) -> bool:
    """Stop only when the watchdog is on, no call is running, and the limit has passed."""
    return limit_s > 0 and not busy and idle_s >= limit_s


@contextmanager
def mark_busy(run_dir: Path) -> Generator[None, None, None]:
    """Keep a marker in ``busy/`` while a tool call runs; do nothing outside a run."""
    busy = run_dir / BUSY_DIR
    if not busy.is_dir():
        yield
        return
    marker = busy / uuid.uuid4().hex
    with suppress(OSError):
        marker.touch()
    try:
        yield
    finally:
        with suppress(OSError):
            marker.unlink()


class Watchdog:
    """Watch one agent CLI launch; ``stop`` is the cancel event to pass to the launcher."""

    def __init__(
        self, run_dir: Path, idle_s: float, on_stall: Callable[[], None] | None = None
    ) -> None:
        self.busy_dir = ensure_private_dir(run_dir / BUSY_DIR)
        for stale in self.busy_dir.iterdir():
            with suppress(OSError):
                stale.unlink()
        self.idle_s = idle_s
        self.stop = threading.Event()
        self.stalled = False
        self._on_stall = on_stall
        self._last = time.time()

    def touch(self) -> None:
        self._last = time.time()

    def wrap(self, fn: Callable[[str], None] | None) -> Callable[[str], None]:
        """Count each stdout line as progress, then pass it on."""

        def _on_line(line: str) -> None:
            self.touch()
            if fn is not None:
                fn(line)

        return _on_line

    def _busy(self) -> bool:
        try:
            with os.scandir(self.busy_dir) as entries:
                return any(True for _ in entries)
        except OSError:
            return False

    def check(self, now: float) -> bool:
        """Return whether to stop at ``now``; a running or just-finished call is progress."""
        busy = self._busy()
        with suppress(OSError):
            self._last = max(self._last, self.busy_dir.stat().st_mtime)
        if busy:
            self._last = now
        return should_stop(busy, now - self._last, self.idle_s)

    def _loop(self, cancel: threading.Event | None, finished: threading.Event) -> None:
        while not finished.wait(_POLL_S):
            if cancel is not None and cancel.is_set():
                self.stop.set()
                return
            if self.check(time.time()):
                self.stalled = True
                self.stop.set()
                if self._on_stall is not None:
                    self._on_stall()
                return


@contextmanager
def watch(
    run_dir: Path,
    idle_s: float,
    cancel: threading.Event | None = None,
    on_stall: Callable[[], None] | None = None,
) -> Generator[Watchdog, None, None]:
    """Run a watchdog thread for one launch; it also forwards the caller's ``cancel``."""
    dog = Watchdog(run_dir, idle_s, on_stall)
    finished = threading.Event()
    thread = threading.Thread(
        target=dog._loop, args=(cancel, finished), name="rio-watchdog", daemon=True
    )
    thread.start()
    try:
        yield dog
    finally:
        finished.set()
        thread.join(timeout=5)
