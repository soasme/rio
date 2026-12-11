from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from rio import cmd
from rio.cmd import CmdManager
from rio.mcp import Server


class Collector:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []
        self.ended = threading.Event()

    def __call__(self, sender: str, body: str, data: dict[str, Any]) -> None:
        self.events.append((sender, body, data))
        if data.get("end"):
            self.ended.set()


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cmd, "NOTIFY_INTERVAL_S", 0.05)


def _manager(tmp_path: Path, notify: Collector | None) -> CmdManager:
    return CmdManager(tmp_path, tmp_path / "out", notify=notify)


def test_output_streams_then_one_end_event(tmp_path: Path) -> None:
    got = Collector()
    m = _manager(tmp_path, got)
    try:
        n = m.clone()
        m.ctl(n, "notify\nexec echo one; sleep 0.3; echo two; echo oops >&2; printf tail")
        assert got.ended.wait(10)
    finally:
        m.close()
    *lines, end = got.events
    assert all(sender == f"cmd/{n}" for sender, _, _ in got.events)
    out = "\n".join(body for _, body, data in lines if data["stream"] == "stdout")
    assert out.split("\n") == ["one", "two", "tail"]
    assert [b for _, b, d in lines if d["stream"] == "stderr"] == ["oops"]
    assert end[2] == {"cmd": n, "end": True, "status": "exit 0", "returncode": 0}
    assert end[1].startswith("exit 0 after ") and end[1].endswith(
        "s: echo one; sleep 0.3; " + "echo two; echo oops >&2; printf tail"
    )


def test_notify_on_a_running_command(tmp_path: Path) -> None:
    got = Collector()
    m = _manager(tmp_path, got)
    try:
        n = m.clone()
        m.ctl(n, "exec sleep 0.2; exit 4")
        m.ctl(n, "notify")
        m.ctl(n, "notify")
        assert got.ended.wait(10)
    finally:
        m.close()
    assert [d for _, _, d in got.events] == [
        {"cmd": n, "end": True, "status": "exit 4", "returncode": 4}
    ]


def test_notify_after_exit_or_without_inbox_is_refused(tmp_path: Path) -> None:
    m = _manager(tmp_path, Collector())
    try:
        n = m.clone()
        m.ctl(n, "exec true")
        m.wait(n)
        with pytest.raises(PermissionError, match="notify after exit"):
            m.ctl(n, "notify")
    finally:
        m.close()
    bare = _manager(tmp_path, None)
    try:
        with pytest.raises(OSError, match="needs a run inbox"):
            bare.ctl(bare.clone(), "notify")
    finally:
        bare.close()


def test_large_bursts_are_capped() -> None:
    lines = [str(i) for i in range(120)]
    body = cmd._batch(lines)
    assert body.split("\n")[: cmd.NOTIFY_MAX_LINES] == lines[: cmd.NOTIFY_MAX_LINES]
    assert body.endswith("\n[70 more lines in data]")
    wide = cmd._batch(["x" * 10_000])
    assert len(wide) == cmd.NOTIFY_MAX_CHARS and wide.endswith("...")


def test_events_reach_the_model_on_the_next_call(tmp_path: Path) -> None:
    server = Server(tmp_path, tmp_path / "out")

    def call(code: str) -> str:
        r = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": code}},
            }
        )
        assert r is not None
        return r["result"]["content"][0]["text"]

    try:
        # An event can ride on any later result, including this call's own.
        text = call(
            'with open("/cmd/clone", "r+") as f:\n'
            '    f.write("notify\\nexec echo built")\n'
            "    print(f.read())\n"
        )
        deadline = time.monotonic() + 10
        while "exit 0 after" not in text and time.monotonic() < deadline:
            time.sleep(0.1)
            text += call("print(1)")
    finally:
        server.close()
    assert "[system/notify/normal from cmd/0]: built" in text
    assert "[system/notify/normal from cmd/0]: exit 0 after" in text
