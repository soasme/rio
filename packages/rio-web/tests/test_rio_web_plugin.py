from __future__ import annotations

import http.client
import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import rio
import rio_web
from rio.api import RunResult
from rio.inbox import ActiveRun
from rio.sessions import SESSION_EVENTS_FILE, SessionRecord, write_session_meta
from rio.snapshots import SnapshotStore
from rio_web import WebServer
from rio_web.chat import conversation, items, log_turn, title


def _record(
    root: Path, run_id: str, task: str, returncode: int | None, started: str, cwd: str | Path = ""
) -> Path:
    run_dir = root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    write_session_meta(
        run_dir,
        SessionRecord(
            run_id=run_id,
            run_dir=run_dir,
            task=task,
            agent="claude",
            cwd=str(cwd),
            status="running" if returncode is None else "done",
            returncode=returncode,
            started_at=started,
            final_text="ok",
        ),
    )
    _events(run_dir, {"type": "result", "result": "ok"})
    return run_dir


def _events(run_dir: Path, *events: dict[str, Any]) -> None:
    with (run_dir / SESSION_EVENTS_FILE).open("a") as f:
        for event in events:
            f.write(json.dumps({"ts": "", "event": event}) + "\n")


def _assistant(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}}


ACTIVE: list[ActiveRun] = []


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    runs = tmp_path / "runs"
    work = tmp_path.resolve()
    other = (tmp_path / "other-project").resolve()
    other.mkdir()
    _record(runs, "done1", "tidy <b>up</b>", 0, "2026-12-10T10:00:00+00:00", cwd=work)
    _record(runs, "fail1", "migrate db", 2, "2026-12-10T09:00:00+00:00", cwd=work)
    _record(runs, "stop1", "rename module", 143, "2026-12-10T07:00:00+00:00", cwd=work)
    _record(runs, "live1", "write docs", None, "2026-12-10T11:00:00+00:00", cwd=work)
    _record(runs, "other1", "other repo task", 0, "2026-12-10T12:00:00+00:00", cwd=other)
    stuck = _record(runs, "stuck1", "long e2e", None, "2026-12-10T08:00:00+00:00", cwd=work)
    old = time.time() - rio_web.QUIET_S - 60
    os.utime(stuck / SESSION_EVENTS_FILE, (old, old))
    ACTIVE[:] = [ActiveRun("live1", 1, str(work), ""), ActiveRun("stuck1", 1, str(work), "")]
    monkeypatch.setattr(rio_web, "list_active_runs", lambda _root: list(ACTIVE))
    return runs


class FakeRunner:
    """Stands in for ``rio.run``: writes a reply as the agent would, after ``release``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.release = threading.Event()
        self.release.set()
        self.boot = threading.Event()  # gates writing run.json, as rio.run does a moment in
        self.boot.set()
        self.fail = False

    def __call__(self, task: str, **kw: Any) -> RunResult:
        self.calls.append((task, kw))
        run_id = kw.get("run_id") or kw["resume"]
        run_dir = self.root / run_id
        if self.fail:
            raise RuntimeError("agent CLI not found")
        self.boot.wait(5)
        if kw.get("run_id"):
            _record(self.root, run_id, task, None, "2026-12-11T00:00:00+00:00", cwd=kw["cwd"])
        _events(run_dir, _assistant({"type": "text", "text": f"echo: {task}"}))
        self.release.wait(5)
        cancelled = kw["cancel"].is_set()
        return RunResult(
            returncode=130 if cancelled else 0, run_id=run_id, run_dir=run_dir, agent="claude"
        )


@pytest.fixture
def runner(root: Path) -> FakeRunner:
    return FakeRunner(root)


@pytest.fixture
def server(root: Path, runner: FakeRunner, tmp_path: Path) -> Iterator[WebServer]:
    srv = WebServer(0, root=lambda: root, cwd=tmp_path, runner=runner)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.stopping.set()
    srv.shutdown()
    srv.server_close()


def _req(
    srv: WebServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    host: str | None = None,
    cookie: bool = True,
    header: bool = True,
    origin: str | None = "same",
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    headers = {"Host": host or f"127.0.0.1:{srv.port}"}
    if cookie:
        headers["Cookie"] = f"{rio_web.COOKIE}={srv.token}"
    data = None
    if method == "POST":
        data = json.dumps(body or {})
        headers["Content-Type"] = "application/json"
        if header:
            headers["X-Rio-Token"] = srv.token
        if origin is not None:
            headers["Origin"] = f"http://127.0.0.1:{srv.port}" if origin == "same" else origin
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    out = (resp.status, dict(resp.getheaders()), resp.read().decode())
    conn.close()
    return out


def _until(check: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)


def test_link_cookie_host_and_nonce(server: WebServer) -> None:
    assert _req(server, "GET", "/", cookie=False)[0] == 403
    assert _req(server, "GET", "/api/sessions", cookie=False)[0] == 403
    rebound = f"evil.example:{server.port}"
    assert _req(server, "GET", f"/?t={server.token}", host=rebound, cookie=False)[0] == 403
    assert _req(server, "GET", "/", host=rebound)[0] == 403
    assert _req(server, "GET", "/?t=wrong", cookie=False)[0] == 403

    code, headers, _ = _req(server, "GET", f"/?t={server.token}", cookie=False)
    assert code == 303 and headers["Location"] == "/"
    assert "HttpOnly" in headers["Set-Cookie"] and "SameSite=Strict" in headers["Set-Cookie"]

    code, headers, page = _req(server, "GET", "/")
    csp = headers["Content-Security-Policy"]
    nonce = csp.split("'nonce-")[1].split("'")[0]
    assert code == 200 and "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp
    assert page.count(f'nonce="{nonce}"') == 2 and "{{" not in page
    assert _req(server, "GET", "/")[1]["Content-Security-Policy"] != csp  # fresh per response


def test_posts_need_cookie_header_and_origin(server: WebServer, runner: FakeRunner) -> None:
    send = {"text": "hi", "agent": "claude"}
    assert _req(server, "POST", "/api/send", send, cookie=False)[0] == 403
    assert _req(server, "POST", "/api/send", send, header=False)[0] == 403
    assert _req(server, "POST", "/api/send", send, origin="http://evil.example")[0] == 403
    assert _req(server, "POST", "/api/send", send, origin=None)[0] == 403
    assert _req(server, "POST", "/api/send", send, host=f"evil.example:{server.port}")[0] == 403
    assert runner.calls == []


def test_sessions_attention_first(server: WebServer, root: Path) -> None:
    (root / "empty1").mkdir()  # `rio ext run` scratch, or a run that never started
    (root / "mcp1" / "out").mkdir(parents=True)
    code, _, body = _req(server, "GET", "/api/sessions")
    data = json.loads(body)
    assert code == 200 and "claude" in data["agents"]
    states = [(s["run_id"], s["state"], s["attention"]) for s in data["sessions"]]
    assert states == [
        ("stuck1", "quiet", True),
        ("fail1", "failed", True),
        ("live1", "running", False),
        ("done1", "done", False),
        ("stop1", "stopped", False),  # stopped by a person: no attention, not failed
    ]
    assert data["sessions"][3]["title"] == "tidy <b>up</b>"  # the page sets textContent
    assert data["agents"][0] == "claude"


def test_items_from_each_agent_format() -> None:
    code = {"code": "print(1)"}
    assert items(
        _assistant(
            {"type": "thinking", "thinking": "plan"},
            {"type": "text", "text": "hi"},
            {"type": "tool_use", "id": "t1", "name": "mcp__rio__python", "input": code},
        )
    ) == [
        {"role": "thinking", "text": "plan"},
        {"role": "assistant", "text": "hi"},
        {"role": "tool", "id": "t1", "name": "mcp__rio__python", "input": "print(1)"},
    ]
    user = {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "1"}]},
    }
    assert items(user) == [{"role": "result", "id": "t1", "output": "1"}]
    codex = {"id": "i1", "type": "mcp_tool_call", "tool": "python", "arguments": code}
    assert items({"type": "item.started", "item": codex})[0]["input"] == "print(1)"
    done = {**codex, "result": {"content": [{"type": "text", "text": "1"}]}}
    assert items({"type": "item.completed", "item": done}) == [
        {"role": "result", "id": "i1", "output": "1"}
    ]
    reply = {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}
    assert items(reply) == [{"role": "assistant", "text": "ok"}]
    gemini = {"type": "message", "role": "assistant", "content": "o", "delta": True}
    assert items(gemini) == [{"role": "assistant", "text": "o", "delta": True}]
    assert items({"type": "system", "subtype": "init"}) == []
    agy_tool = {
        "event": "step_update",
        "step_update": {
            "step_index": 2,
            "state": "ACTIVE",
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls"}},
        },
    }
    assert items(agy_tool) == [
        {"role": "tool", "id": "2", "name": "run_command", "input": '{"CommandLine": "ls"}'}
    ]
    agy_done = {
        "event": "step_update",
        "step_update": {
            "step_index": 2,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {"name": "run_command", "output": "README.md"},
        },
    }
    assert items(agy_done) == [{"role": "result", "id": "2", "output": "README.md"}]
    agy_text = {
        "event": "step_update",
        "step_update": {
            "step_index": 3,
            "state": "ACTIVE",
            "step_type": "agent_response",
            "text_delta": "hi",
        },
    }
    assert items(agy_text) == [{"role": "assistant", "text": "hi", "delta": True}]


def _bare(shown: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chat items without their timestamps."""
    return [{k: v for k, v in item.items() if k != "ts"} for item in shown]


def test_conversation_interleaves_turns_once(root: Path) -> None:
    run_dir = root / "done1"
    items_, events, turns = conversation(run_dir)
    assert items_ == [{"role": "user", "text": "tidy <b>up</b>"}] and (events, turns) == (1, 1)
    log_turn(run_dir, "user", "and now?")
    # the logged turn replaces the fallback task, so a fresh load shows only logged turns
    assert _bare(conversation(run_dir)[0]) == [{"role": "user", "text": "and now?"}]
    new, events, turns = conversation(run_dir, 1, 0)
    assert _bare(new) == [{"role": "user", "text": "and now?"}] and (events, turns) == (1, 1)
    assert new[0]["ts"].endswith("+00:00")  # the page times a turn from it
    assert conversation(run_dir, events, turns)[0] == []  # not sent twice
    _events(run_dir, _assistant({"type": "text", "text": "done"}))
    assert conversation(run_dir, events, turns)[0] == [{"role": "assistant", "text": "done"}]
    with (run_dir / "events.jsonl").open("a", encoding="utf-8") as f:
        reply = _assistant({"type": "text", "text": "x"})
        f.write(json.dumps({"ts": "2026-01-01T00:00:09+00:00", "event": reply}) + "\n")
    assert conversation(run_dir, events + 1, turns)[0][0]["ts"] == "2026-01-01T00:00:09+00:00"
    assert title(run_dir, "latest task") == "and now?"  # resume overwrites run.json's task
    assert oct((run_dir / "web.jsonl").stat().st_mode & 0o777) == "0o600"


def test_new_chat_runs_in_cwd_and_streams(
    server: WebServer, runner: FakeRunner, root: Path, tmp_path: Path
) -> None:
    runner.release.clear()
    runner.boot.clear()
    code, _, body = _req(server, "POST", "/api/send", {"text": "hello", "agent": "codex"})
    data = json.loads(body)
    assert code == 200 and data["route"] == "start"
    run_id = data["run_id"]
    _until(lambda: runner.calls)
    task, kw = runner.calls[0]
    assert task == "hello" and kw["agent"] == "codex" and kw["cwd"] == tmp_path.resolve()
    assert kw["run_id"] == run_id and kw["output_format"] == "json" and kw["snapshot"]
    assert not (root / run_id / "run.json").exists()  # the page opens its stream right away

    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    headers = {"Host": f"127.0.0.1:{server.port}", "Cookie": f"{rio_web.COOKIE}={server.token}"}
    conn.request("GET", f"/api/s/{run_id}/stream", headers=headers)
    resp = conn.getresponse()
    assert resp.status == 200 and resp.getheader("Content-Type") == "text/event-stream"
    runner.boot.set()

    def next_data() -> dict[str, Any]:
        while True:
            line = resp.fp.readline().decode()
            if line.startswith("data: "):
                return json.loads(line[6:])

    first = next_data()
    assert first["running"] and first["ours"]
    shown = first["items"]
    while len(shown) < 2:
        shown += next_data()["items"]
    assert [(i["role"], i["text"]) for i in shown] == [
        ("user", "hello"),
        ("assistant", "echo: hello"),
    ]
    from rio.meter import Meter

    Meter(started_at=1.0, input_tokens=400, output_tokens=50, context_tokens=400).write(
        root / run_id
    )
    meter_msg = next_data()
    assert meter_msg["meter"]["tokens"] == 450
    assert meter_msg["meter"]["context_tokens"] == 400
    runner.release.set()
    done = next_data()
    assert done["items"] == [] and not done["running"] and not done["ours"]
    assert done["meter"]["tokens"] == 450
    conn.close()


def test_reply_resumes_and_two_tabs_cannot_both_start(
    server: WebServer, runner: FakeRunner
) -> None:
    runner.release.clear()
    assert (
        json.loads(_req(server, "POST", "/api/send", {"text": "more", "run_id": "done1"})[2])[
            "route"
        ]
        == "start"
    )
    code, _, body = _req(server, "POST", "/api/send", {"text": "again", "run_id": "done1"})
    assert code == 409 and "starting" in json.loads(body)["error"]
    _until(lambda: runner.calls)
    assert runner.calls[0][1]["resume"] == "done1" and len(runner.calls) == 1
    assert runner.calls[0][1]["snapshot"]
    assert _req(server, "POST", "/api/stop", {"run_id": "done1"})[0] == 200
    runner.release.set()
    _until(lambda: not server.claimed())
    assert _req(server, "POST", "/api/stop", {"run_id": "done1"})[0] == 409


def test_running_session_is_steered(
    server: WebServer, runner: FakeRunner, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, str]] = []

    def steer(run_id: str, body: str, **_kw: Any) -> bool:
        sent.append((run_id, body))
        return True

    monkeypatch.setattr(rio, "steer", steer)
    code, _, body = _req(server, "POST", "/api/send", {"text": "focus", "run_id": "live1"})
    assert code == 200 and json.loads(body)["route"] == "steer"
    assert sent == [("live1", "focus")] and runner.calls == []
    assert _bare(conversation(root / "live1")[0])[-1] == {"role": "user", "text": "focus"}
    code, _, body = _req(server, "POST", "/api/stop", {"run_id": "live1"})
    assert code == 409  # started elsewhere


def test_failed_start_shows_in_chat(server: WebServer, runner: FakeRunner, root: Path) -> None:
    runner.fail = True
    assert _req(server, "POST", "/api/send", {"text": "x", "run_id": "done1"})[0] == 200
    _until(lambda: not server.claimed())
    shown = _bare(conversation(root / "done1")[0])
    assert shown[-1] == {"role": "error", "text": "rio-web: agent CLI not found"}


def test_bad_requests(server: WebServer) -> None:
    assert _req(server, "POST", "/api/send", {"text": " "})[0] == 409
    assert _req(server, "POST", "/api/send", {"text": "x", "agent": "nope"})[0] == 409
    assert _req(server, "POST", "/api/send", {"text": "x", "run_id": "../etc"})[0] == 400
    assert _req(server, "POST", "/api/send", {"text": "x", "run_id": "missing"})[0] == 404
    assert _req(server, "GET", "/api/s/missing/stream")[0] == 404
    assert _req(server, "GET", "/api/s/..%2Fx/stream")[0] == 404


def test_sessions_scoped_to_server_cwd(server: WebServer) -> None:
    # other1 belongs to another directory: hidden from list, stream, diff, and send
    data = json.loads(_req(server, "GET", "/api/sessions")[2])
    assert "other1" not in [s["run_id"] for s in data["sessions"]]
    assert _req(server, "GET", "/api/s/other1/stream")[0] == 404
    assert _req(server, "GET", "/api/s/other1/diff")[0] == 404
    assert _req(server, "POST", "/api/send", {"text": "hi", "run_id": "other1"})[0] == 404


def test_web_command_uses_ctx_cwd_and_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    mcp_cfg = tmp_path / "mcp.json"
    defaults = rio.RunDefaults(
        agent="codex",
        model="gpt-5.4",
        thinking="high",
        verify="pytest -q",
        mcp_configs=(mcp_cfg,),
    )
    seen: list[tuple[int, Path | None, rio.RunDefaults | None]] = []

    class _FakeServer:
        def __init__(
            self,
            port: int,
            cwd: Path | None = None,
            defaults: rio.RunDefaults | None = None,
        ) -> None:
            seen.append((port, cwd, defaults))
            self.cwd = (cwd or Path.cwd()).resolve()
            self.url = f"http://127.0.0.1:{port}/?t=tok"
            self.stopping = threading.Event()

        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return

    monkeypatch.setattr(rio_web, "WebServer", _FakeServer)
    ctx = rio.ExtensionContext(
        cwd=target,
        run_dir=tmp_path,
        run_id="r1",
        mode="command",
        runtime=rio.ExtensionRuntime(),
        run_defaults=defaults,
    )
    assert rio_web.web(["9001"], ctx) == 0
    assert seen == [(9001, target, defaults)]


def test_web_forwards_run_defaults_to_new_and_resumed_turns(
    root: Path, runner: FakeRunner, tmp_path: Path
) -> None:
    mcp_cfg = tmp_path / "mcp.json"
    ext_file = tmp_path / "ext.py"
    defaults = rio.RunDefaults(
        agent="codex",
        model="gpt-5.4",
        thinking="high",
        verify="pytest -q",
        mcp_configs=(mcp_cfg,),
        extensions=(ext_file,),
        extension_flags={"strict": True},
    )
    srv = WebServer(0, root=lambda: root, cwd=tmp_path, runner=runner, defaults=defaults)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # /api/sessions exposes default agent/model with default agent first
        code, _, body = _req(srv, "GET", "/api/sessions")
        listing = json.loads(body)
        assert code == 200
        assert listing["default_agent"] == "codex"
        assert listing["default_model"] == "gpt-5.4"
        assert listing["agents"][0] == "codex"

        # New chat forwards all run defaults (and uses default agent when omitted)
        code, _, body = _req(srv, "POST", "/api/send", {"text": "check it"})
        assert code == 200
        _until(lambda: len(runner.calls) == 1)
        _, kw = runner.calls[0]
        assert kw["agent"] == "codex"
        assert kw["thinking"] == "high"
        assert kw["verify"] == "pytest -q"
        assert kw["mcp_configs"] == (mcp_cfg,)
        assert kw["extensions"] == (ext_file,)
        assert kw["extension_flags"] == {"strict": True}

        # Choosing gemini skips unsupported thinking rather than failing
        code, _, body = _req(srv, "POST", "/api/send", {"text": "hi gemini", "agent": "gemini"})
        assert code == 200
        _until(lambda: len(runner.calls) == 2)
        _, gkw = runner.calls[1]
        assert gkw["agent"] == "gemini"
        assert "thinking" not in gkw
        assert gkw["mcp_configs"] == (mcp_cfg,)

        # Resuming an existing claude chat also forwards mcp_configs, extensions, verify, thinking
        code, _, body = _req(srv, "POST", "/api/send", {"text": "follow up", "run_id": "done1"})
        assert code == 200
        _until(lambda: len(runner.calls) == 3)
        _, rkw = runner.calls[2]
        assert rkw["resume"] == "done1"
        assert rkw["thinking"] == "high"
        assert rkw["verify"] == "pytest -q"
        assert rkw["mcp_configs"] == (mcp_cfg,)
        assert rkw["extensions"] == (ext_file,)
        assert rkw["extension_flags"] == {"strict": True}
    finally:
        srv.stopping.set()
        srv.shutdown()
        srv.server_close()


def test_ext_run_cli_populates_run_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rio.cli import app

    mcp_cfg = tmp_path / "mcp.json"
    mcp_cfg.write_text('{"mcpServers": {}}')
    ext_file = tmp_path / "capture_ext.py"
    captured: list[rio.RunDefaults] = []

    ext_file.write_text(
        "from rio.extensions import ExtensionAPI, ExtensionContext\n"
        "def setup(rio: ExtensionAPI) -> None:\n"
        "    rio.register_command('probe', lambda _argv, ctx: 0, description='probe')\n"
    )
    orig_run_command = rio.ExtensionRuntime.run_command

    def _spy(
        self: rio.ExtensionRuntime, name: str, argv: list[str], ctx: rio.ExtensionContext
    ) -> int:
        captured.append(ctx.run_defaults)
        return orig_run_command(self, name, argv, ctx)

    monkeypatch.setattr(rio.ExtensionRuntime, "run_command", _spy)
    app(
        [
            "ext",
            "run",
            "probe",
            "--cwd",
            str(tmp_path),
            "-a",
            "codex",
            "-m",
            "gpt-5.4",
            "-t",
            "high",
            "--verify",
            "pytest -q",
            "--mcp-config",
            str(mcp_cfg),
            "-e",
            str(ext_file),
        ]
    )
    assert len(captured) == 1
    d = captured[0]
    assert d.agent == "codex"
    assert d.model == "gpt-5.4"
    assert d.thinking == "high"
    assert d.verify == "pytest -q"
    assert d.mcp_configs == (mcp_cfg,)
    assert d.extensions == (ext_file,)


def test_changes_show_what_the_turn_changed(
    root: Path, runner: FakeRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    work = tmp_path / "work"
    work.mkdir()
    (work / "app.py").write_text("x = 1\n")
    snap = SnapshotStore(work).create(label="run").snapshot_id
    run_dir = root / "edit1"
    run_dir.mkdir()
    write_session_meta(
        run_dir, SessionRecord(run_id="edit1", run_dir=run_dir, cwd=str(work), snapshot_id=snap)
    )
    _record(root, "nosnap1", "no snapshot", 0, "2026-12-10T10:00:00+00:00", cwd=work)
    (work / "app.py").write_text("x = 2\n")
    (work / "new.py").write_text("y = 1\n")

    srv = WebServer(0, root=lambda: root, cwd=work, runner=runner)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        code, _, body = _req(srv, "GET", "/api/s/edit1/diff")  # running: to the workspace now
        data = json.loads(body)
        assert code == 200 and data["snapshot_id"] == snap and not data["truncated"]
        assert "-x = 1\n+x = 2" in data["diff"] and "+++ b/new.py" in data["diff"]

        no_snap = json.loads(_req(srv, "GET", "/api/s/nosnap1/diff")[2])
        assert no_snap == {"snapshot_id": None, "diff": "", "truncated": False}
        assert _req(srv, "GET", "/api/s/nope1/diff")[0] == 404
        assert _req(srv, "GET", "/api/s/..%2Fx/diff")[0] == 404
        assert _req(srv, "GET", "/api/s/edit1/diff", cookie=False)[0] == 403
    finally:
        srv.stopping.set()
        srv.shutdown()
        srv.server_close()
