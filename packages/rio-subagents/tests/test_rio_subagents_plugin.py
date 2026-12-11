from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import rio
import rio_subagents
from rio.api import RunResult
from rio.extensions import ExtensionContext, ExtensionRuntime
from rio.mcp import Server
from rio_subagents import MAX_DEPTH, MAX_RUNNING, Pool, depth_of, final_text, lineage_dir


@pytest.fixture(autouse=True)
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # Rio uses a legacy ~/.rio while the XDG directory does not exist; create it.
    (tmp_path / "state" / "rio").mkdir(parents=True)
    assert lineage_dir().is_relative_to(tmp_path)
    return tmp_path / "state"


class FakeRun:
    """Stands in for ``rio.run``: records calls and ends when released or cancelled."""

    def __init__(self, reply: str = "all done") -> None:
        self.calls: list[dict[str, Any]] = []
        self.release = threading.Event()
        self.reply = reply

    def __call__(self, task: str, **kwargs: Any) -> RunResult:
        self.calls.append({"task": task, **kwargs})
        cancel: threading.Event = kwargs["cancel"]
        while not (self.release.is_set() or cancel.is_set()):
            time.sleep(0.01)
        code = 130 if cancel.is_set() else 0
        return RunResult(
            returncode=code,
            run_id=kwargs["run_id"],
            run_dir=Path("/nonexistent"),
            agent=kwargs.get("agent") or "claude",
            events=[{"type": "result", "result": self.reply}, {"type": "rio.run", "result": "x"}],
        )


def _ctx(tmp_path: Path, run_id: str = "parent") -> ExtensionContext:
    return ExtensionContext(
        cwd=tmp_path, run_dir=tmp_path, run_id=run_id, mode="mcp", runtime=ExtensionRuntime()
    )


def _wait_state(pool: Pool, n: str, state: str) -> str:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = pool.status(n)
        if f" {state} " in status:
            return status
        time.sleep(0.01)
    raise AssertionError(pool.status(n))


def test_final_text() -> None:
    assert final_text([{"type": "result", "result": "claude says"}]) == "claude says"
    codex = {"type": "item.completed", "item": {"type": "agent_message", "text": "codex says"}}
    assert final_text([{"type": "turn.started"}, codex, {"type": "turn.completed"}]) == "codex says"
    assert final_text([{"type": "rio.stdout", "text": "noise"}]) == ""


def test_settings_then_run(tmp_path: Path) -> None:
    fake = FakeRun()
    pool = Pool(fake)
    n = str(pool.clone())
    assert pool.status(n).startswith(f"subagents/{n} Open claude - - 0.0 -")
    with pytest.raises(ValueError, match="Unknown agent"):
        pool.ctl(n, "agent gpt", _ctx(tmp_path))
    with pytest.raises(ValueError, match="Unknown thinking"):
        pool.ctl(n, "thinking huge", _ctx(tmp_path))
    with pytest.raises(ValueError, match="Unknown ctl"):
        pool.ctl(n, "go now", _ctx(tmp_path))
    with pytest.raises(ValueError, match="needs a task"):
        pool.ctl(n, "run", _ctx(tmp_path))
    with pytest.raises(PermissionError, match="has not ended"):
        pool.result(n)

    pool.ctl(
        n,
        "agent codex\nmodel o4\nthinking low\nverify make test\nrun fix it\nand test",
        _ctx(tmp_path),
    )
    status = _wait_state(pool, n, "Running")
    [call] = fake.calls
    assert call["task"] == "fix it\nand test"
    assert (call["agent"], call["model"], call["thinking"]) == ("codex", "o4", "low")
    assert call["verify"] == "make test" and call["output_format"] == "json"
    assert call["cwd"] == tmp_path and call["run_id"] in status
    with pytest.raises(PermissionError, match="settings cannot change"):
        pool.ctl(n, "model other", _ctx(tmp_path))
    with pytest.raises(PermissionError, match="already run"):
        pool.ctl(n, "run again", _ctx(tmp_path))

    record = json.loads((lineage_dir() / f"{call['run_id']}.json").read_text())
    assert record == {"parent": "parent", "depth": 1, "n": int(n)}
    assert depth_of(call["run_id"]) == 1 and depth_of("unknown") == 0

    fake.release.set()
    assert _wait_state(pool, n, "Done").endswith(" 0\n")
    assert pool.result(n) == "all done"


def test_kill_and_close(tmp_path: Path) -> None:
    pool = Pool(FakeRun())
    a, b = str(pool.clone()), str(pool.clone())
    pool.ctl(a, "run one", _ctx(tmp_path))
    pool.ctl(b, "run two", _ctx(tmp_path))
    pool.ctl(a, "kill", _ctx(tmp_path))
    assert _wait_state(pool, a, "Killed").endswith(" 130\n")
    with pytest.raises(PermissionError, match="has ended"):
        pool.ctl(a, "kill", _ctx(tmp_path))
    with pytest.raises(PermissionError, match="is not running"):
        pool.ctl(a, "steer late", _ctx(tmp_path))
    pool.close()
    assert " Killed " in pool.status(b)


def test_limits(tmp_path: Path) -> None:
    pool = Pool(FakeRun())
    deep = lineage_dir()
    deep.mkdir(parents=True, exist_ok=True)
    (deep / "deep.json").write_text(json.dumps({"parent": "x", "depth": MAX_DEPTH, "n": 0}))
    with pytest.raises(PermissionError, match="nest"):
        pool.ctl(str(pool.clone()), "run deeper", _ctx(tmp_path, run_id="deep"))

    for _ in range(MAX_RUNNING):
        pool.ctl(str(pool.clone()), "run busy", _ctx(tmp_path))
    with pytest.raises(PermissionError, match="limit is 8"):
        pool.ctl(str(pool.clone()), "run one more", _ctx(tmp_path))
    pool.close()


def test_steer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str]] = []
    live = {"ok": True}

    def fake_steer(run_id: str, body: str, **_kwargs: Any) -> bool:
        sent.append((run_id, body))
        return live["ok"]

    monkeypatch.setattr(rio, "steer", fake_steer)
    pool = Pool(FakeRun())
    n = str(pool.clone())
    with pytest.raises(PermissionError, match="not running"):
        pool.ctl(n, "steer hi", _ctx(tmp_path))
    pool.ctl(n, "run work", _ctx(tmp_path))
    pool.ctl(n, "steer focus on\nthe parser", _ctx(tmp_path))
    run_id = pool.status(n).split()[4]
    assert sent == [(run_id, "focus on\nthe parser")]
    live["ok"] = False
    with pytest.raises(PermissionError, match="retry"):
        pool.ctl(n, "steer again", _ctx(tmp_path))
    pool.close()


def test_codemode_starts_agents_and_hears_them_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeRun(reply="Pagination added.\nAll 12 tests pass.")
    monkeypatch.setattr(rio, "run", fake)
    rt = ExtensionRuntime()
    rt.load_setup("rio_subagents", rio_subagents.setup)
    server = Server(tmp_path, tmp_path / "out", extensions=rt)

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
        text = call(
            'with open("/mnt/subagents/clone", "r+") as f:\n'
            '    f.write("model haiku\\nrun add pagination")\n'
            "    n = f.read().strip()\n"
            'print("started", n)\n'
            'print(open("/mnt/subagents/").read())\n'
            'print(open(f"/mnt/subagents/{n}/status").read())\n'
        )
        assert "started 0" in text and "0/" in text and "subagents/0 Running claude haiku" in text
        assert fake.calls[0]["task"] == "add pagination"
        fake.release.set()
        deadline = time.monotonic() + 10
        while "from subagents/0]" not in text and time.monotonic() < deadline:
            time.sleep(0.05)
            text += call("print(1)")
        assert "[system/steer/normal from subagents/0]: done, exit 0 after" in text
        assert "Pagination added. All 12 tests pass." in text
        failed = call(
            'with open("/mnt/subagents/clone", "r+") as f:\n'
            '    f.write("agent nope\\nrun x")\n'
            'print(open("/mnt/subagents/").read())'
        )
        assert "Unknown agent" in failed
        assert call('print(open("/mnt/subagents/").read())').startswith("clone\n0/\n[exit")
        assert "Pagination added.\nAll 12 tests pass." in call(
            'print(open("/mnt/subagents/0/result").read())'
        )
    finally:
        server.close()
