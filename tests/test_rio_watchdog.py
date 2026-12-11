from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

import rio
from rio import tools
from rio.mcp import Server
from rio.watchdog import (
    BUSY_DIR,
    DEFAULT_IDLE_S,
    STALL_EXIT_CODE,
    Watchdog,
    load_idle_s,
    mark_busy,
    should_stop,
)


@pytest.mark.parametrize(
    ("busy", "idle", "limit", "stop"),
    [
        (False, 10, 10, True),
        (False, 9, 10, False),
        (True, 10_000, 10, False),
        (False, 10_000, 0, False),
    ],
)
def test_should_stop(busy: bool, idle: float, limit: float, stop: bool) -> None:
    assert should_stop(busy, idle, limit) is stop


def test_load_idle_s(tmp_path: Path) -> None:
    assert load_idle_s(tmp_path) == DEFAULT_IDLE_S
    for value, expected in ((0, 0), (5, 5), (-1, DEFAULT_IDLE_S), ("x", DEFAULT_IDLE_S)):
        (tmp_path / "config.json").write_text(json.dumps({"watchdog_idle_s": value}))
        assert load_idle_s(tmp_path) == expected


def test_mark_busy_is_a_no_op_outside_a_run(tmp_path: Path) -> None:
    with mark_busy(tmp_path):
        pass
    assert not (tmp_path / BUSY_DIR).exists()


def test_running_call_holds_off_the_watchdog(tmp_path: Path) -> None:
    dog = Watchdog(tmp_path, idle_s=5)
    with mark_busy(tmp_path):
        assert len(list((tmp_path / BUSY_DIR).iterdir())) == 1
        assert not dog.check(time.time() + 100)
    assert list((tmp_path / BUSY_DIR).iterdir()) == []
    assert not dog.check(time.time() + 4)
    assert dog.check(time.time() + 106)


def test_stale_markers_are_cleared(tmp_path: Path) -> None:
    (tmp_path / BUSY_DIR).mkdir()
    (tmp_path / BUSY_DIR / "left-by-a-killed-server").touch()
    dog = Watchdog(tmp_path, idle_s=5)
    old = time.time() - 60
    os.utime(dog.busy_dir, (old, old))
    assert dog.check(time.time() + 10)


def test_stdout_lines_count_as_progress(tmp_path: Path) -> None:
    dog = Watchdog(tmp_path, idle_s=5)
    seen: list[str] = []
    on_line = dog.wrap(seen.append)
    time.sleep(0.01)
    before = time.time()
    on_line("x\n")
    assert seen == ["x\n"]
    assert not dog.check(before + 4)


def test_mcp_tool_calls_mark_busy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / BUSY_DIR).mkdir()
    during: list[int] = []

    def fake_call(*_args: object, **_kwargs: object) -> tuple[str, bool]:
        during.append(len(list((tmp_path / BUSY_DIR).iterdir())))
        return "ok", False

    monkeypatch.setattr(tools, "call", fake_call)
    server = Server(tmp_path, tmp_path / "out")
    try:
        server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": "print(1)"}},
            }
        )
    finally:
        server.close()
    assert during == [1]
    assert list((tmp_path / BUSY_DIR).iterdir()) == []


def test_silent_agent_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    exe.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    exe.chmod(0o755)
    config = tmp_path / "config" / "rio"
    config.mkdir(parents=True)
    (config / "config.json").write_text(json.dumps({"watchdog_idle_s": 1}))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    project = tmp_path / "project"
    project.mkdir()

    started = time.monotonic()
    result = rio.run("hang", cwd=project, output_format="json", runs_root=tmp_path / "runs")

    assert time.monotonic() - started < 15
    assert result.returncode == STALL_EXIT_CODE
    assert "without progress" in result.stderr
