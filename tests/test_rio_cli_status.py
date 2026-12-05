"""OSC 7501 program status reporting."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

import rio.cli
from rio.cli import app, status


class Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def osc(state: str) -> str:
    return f"\x1b]7501;state={state}:app=rio\x1b\\"


@pytest.mark.parametrize(
    ("override", "stream", "term", "expected"),
    [
        (None, Tty(), "xterm", True),
        (None, io.StringIO(), "xterm", False),
        (None, Tty(), "dumb", False),
        ("0", Tty(), "xterm", False),
        ("1", io.StringIO(), "dumb", True),
        ("yes", io.StringIO(), "xterm", False),
    ],
)
def test_override_beats_detection(
    monkeypatch: pytest.MonkeyPatch,
    override: str | None,
    stream: io.StringIO,
    term: str,
    expected: bool,
) -> None:
    monkeypatch.setenv("TERM", term)
    if override is None:
        monkeypatch.delenv("RIO_PROGRAM_STATUS", raising=False)
    else:
        monkeypatch.setenv("RIO_PROGRAM_STATUS", override)
    assert status.enabled(stream) is expected


def test_report_writes_osc_7501(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "1")
    stream = io.StringIO()
    status.report("working", stream)
    assert stream.getvalue() == osc("working")


@pytest.mark.parametrize(("code", "final"), [(0, "done"), (3, "error")])
def test_run_reports_working_then_outcome(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    code: int,
    final: str,
) -> None:
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "1")
    monkeypatch.setattr(rio.cli, "runs_dir", lambda: tmp_path)
    monkeypatch.setattr(rio.cli, "launch", lambda spec, cwd: code)
    if code == 0:
        app(["run", "do it"])
    else:
        with pytest.raises(SystemExit) as raised:
            app(["run", "do it"])
        assert raised.value.code == code
    err = capsys.readouterr().err
    assert err.startswith(osc("working") + osc(final) + "Run: ")


@pytest.mark.parametrize(("error", "final"), [(KeyboardInterrupt, "idle"), (OSError, "error")])
def test_run_reports_interrupt_and_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    error: type[BaseException],
    final: str,
) -> None:
    def fail(*args: Any) -> int:
        raise error

    monkeypatch.setenv("RIO_PROGRAM_STATUS", "1")
    monkeypatch.setattr(rio.cli, "runs_dir", lambda: tmp_path)
    monkeypatch.setattr(rio.cli, "launch", fail)
    with pytest.raises(SystemExit) as raised:
        app(["run", "do it"])
    assert raised.value.code == (130 if error is KeyboardInterrupt else 1)
    assert capsys.readouterr().err.startswith(osc("working") + osc(final))
