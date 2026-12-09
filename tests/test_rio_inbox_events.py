"""MCP live event client, /mnt/inbox/ VFS, human steering, peer steering, and ACP/MCP steer."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from rio import acp, mcp
from rio.cli import app
from rio.inbox import EventInbox, list_active_runs, send_steering
from rio.mcp_client import McpClient, McpServerConfig


def _write_event_mcp_server(path: Path) -> None:
    """Create a stdio MCP server that pushes async notifications on subscribe/trigger."""
    path.write_text(
        "import json, sys, threading, time\n"
        "lock = threading.Lock()\n"
        "def send(obj):\n"
        "    with lock:\n"
        "        sys.stdout.write(json.dumps(obj) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "def push_later(uri):\n"
        "    time.sleep(0.05)\n"
        "    send({'jsonrpc': '2.0', 'method': 'notifications/resources/updated', "
        "'params': {'uri': uri}})\n"
        "    send({'jsonrpc': '2.0', 'method': 'notifications/message', "
        "'params': {'level': 'warning', 'data': 'build failed on main'}})\n"
        "    send({'jsonrpc': '2.0', 'method': 'notifications/rio/steer', "
        "'params': {'sender': 'mcp:ci', 'body': 're-run pytest after fix', "
        "'priority': 'interrupt'}})\n"
        "for line in sys.stdin:\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    if 'id' not in msg:\n"
        "        continue\n"
        "    rid, method = msg['id'], msg.get('method')\n"
        "    params = msg.get('params') or {}\n"
        "    if method == 'initialize':\n"
        "        res = {'protocolVersion': '2025-06-18',\n"
        "               'capabilities': {'resources': {'subscribe': True}}}\n"
        "    elif method == 'resources/subscribe':\n"
        "        uri = params.get('uri', '')\n"
        "        threading.Thread(target=push_later, args=(uri,), daemon=True).start()\n"
        "        res = {'subscribed': uri}\n"
        "    elif method == 'resources/unsubscribe':\n"
        "        res = {'unsubscribed': params.get('uri', '')}\n"
        "    elif method == 'tools/list':\n"
        "        res = {'tools': [{'name': 'ping', 'description': 'ping'}]}\n"
        "    elif method == 'tools/call':\n"
        "        res = {'content': [{'type': 'text', 'text': 'pong'}]}\n"
        "    else:\n"
        "        res = {}\n"
        "    send({'jsonrpc': '2.0', 'id': rid, 'result': res})\n",
        encoding="utf-8",
    )


def test_mcp_client_live_stdio_notifications_and_subscribe_via_inbox(tmp_path: Path) -> None:
    srv_script = tmp_path / "event_srv.py"
    _write_event_mcp_server(srv_script)
    runs_root = tmp_path / "runs"
    run_out = runs_root / "run-live" / "out"
    servers = {"ci": McpServerConfig(command=sys.executable, args=[str(srv_script)])}

    server = mcp.Server(tmp_path, run_out, servers=servers)
    try:
        # Subscribe to resource updates via /mnt/inbox/subscribe and wait via /mnt/inbox/wait.
        code = (
            'with open("/mnt/inbox/subscribe", "r+") as f:\n'
            '    f.write(repr({"server": "ci", "uri": "ci://builds/42"}))\n'
            "    sub = f.read().strip()\n"
            'assert sub == "subscribed ci ci://builds/42", sub\n'
            'with open("/mnt/inbox/wait", "r+") as f:\n'
            '    f.write("5")\n'
            "    arrived = f.read()\n"
            'assert "ci://builds/42" in arrived or "build failed" in arrived '
            'or "re-run pytest" in arrived, arrived\n'
            'with open("/mnt/inbox/unsubscribe", "r+") as f:\n'
            '    f.write(repr({"server": "ci", "uri": "ci://builds/42"}))\n'
            '    assert "unsubscribed ci ci://builds/42" in f.read()\n'
            'print("SUB_OK")\n'
        )
        res = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": code}},
            }
        )
        assert res is not None
        assert res["result"]["isError"] is False
        assert "SUB_OK" in res["result"]["content"][0]["text"]

        # Wait briefly for all 3 async push notifications to land in the inbox.
        deadline = time.monotonic() + 3.0
        while len(server.inbox.list_events()) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        events = server.inbox.list_events()
        assert len(events) == 3
        kinds = {(e.source, e.kind, e.sender) for e in events}
        assert ("mcp", "mcp_notification", "mcp:ci") in kinds
        assert ("mcp", "steer", "mcp:ci") in kinds
    finally:
        server.close()
    assert not (runs_root / "run-live" / "run.json").exists()


def test_mcp_client_http_sse_notification_dispatched(tmp_path: Path) -> None:
    received: list[tuple[str, str, dict[str, Any]]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            rid = msg.get("id")
            if rid is None:
                self.send_response(202)
                self.end_headers()
                return
            if msg.get("method") == "initialize":
                reply = {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
                }
                body = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            # Return SSE containing a server notification followed by the tool reply.
            notif = {
                "jsonrpc": "2.0",
                "method": "notifications/message",
                "params": {"level": "info", "data": "sse-event-1"},
            }
            reply = {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "ok"}]},
            }
            sse = f"data: {json.dumps(notif)}\n\ndata: {json.dumps(reply)}\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    client = McpClient(
        {"http_ev": McpServerConfig(url=f"http://127.0.0.1:{port}/mcp")},
        on_notification=lambda srv, method, params: received.append((srv, method, params)),
    )
    try:
        assert client.call("http_ev.check", {}) == "ok"
        assert received == [
            ("http_ev", "notifications/message", {"level": "info", "data": "sse-event-1"})
        ]
    finally:
        client.close()
        httpd.shutdown()


def test_human_steer_cli_piggybacks_once_and_acks_via_vfs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    runs_root = home / ".rio" / "runs"
    work = tmp_path / "project"
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))

    server = mcp.Server(work, runs_root / "run-human" / "out")
    try:
        # `rio steer --list` discovers the active run.
        app(["steer", "--list"])
        listed = capsys.readouterr().out
        assert "run-human" in listed
        assert str(work.resolve()) in listed

        # Human steers by --cwd without needing to look up the run ID.
        app(["steer", "--cwd", str(work), "Stop editing auth.py; fix parser.py"])
        assert "Steered run-human" in capsys.readouterr().out

        # Next python call automatically piggybacks the steering message.
        first = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": 'print("step 1")'}},
            }
        )
        assert first is not None
        text1 = first["result"]["content"][0]["text"]
        assert "step 1" in text1
        assert "[rio inbox: 1 new event(s)]" in text1
        assert "Stop editing auth.py; fix parser.py" in text1
        assert text1.splitlines()[-1].startswith("[exit 0,")
        (event,) = server.inbox.list_events()
        eid = event.id

        # Subsequent call does NOT re-piggyback the already-delivered event,
        # while /mnt/inbox/unread still lists it until explicitly acked.
        second = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            'unread = open("/mnt/inbox/unread").read()\n'
                            f'assert "#{eid}" in unread\n'
                            f'detail = open("/mnt/inbox/{eid}").read()\n'
                            'assert "sender: human" in detail\n'
                            f'with open("/mnt/inbox/{eid}/ack", "w") as f:\n'
                            '    f.write("ok")\n'
                            'assert "(no unread events)" in open("/mnt/inbox/unread").read()\n'
                            'print("ACKED")\n'
                        )
                    },
                },
            }
        )
        assert second is not None
        text2 = second["result"]["content"][0]["text"]
        assert "ACKED" in text2
        assert "[rio inbox:" not in text2
    finally:
        server.close()


def test_peer_agent_steering_and_path_traversal_rejection(tmp_path: Path) -> None:
    runs_root = tmp_path / "runs"
    work = tmp_path / "repo"
    work.mkdir()
    agent_a = mcp.Server(work, runs_root / "agent-a" / "out")
    agent_b = mcp.Server(work, runs_root / "agent-b" / "out")
    try:
        # Agent A discovers Agent B via /mnt/inbox/peers and sends a steering message.
        code_a = (
            'peers = open("/mnt/inbox/peers").read()\n'
            'assert "agent-a (self)" in peers\n'
            'assert "agent-b" in peers\n'
            'with open("/mnt/inbox", "r+") as f:\n'
            '    f.write(repr({"to": "agent-b", "body": "schema ready at commit abc"}))\n'
            '    assert f.read().strip() == "sent to agent-b"\n'
            "try:\n"
            '    with open("/mnt/inbox", "r+") as f:\n'
            '        f.write(repr({"to": "../escape", "body": "bad"}))\n'
            "        f.read()\n"
            '    assert False, "expected ValueError"\n'
            "except ValueError:\n"
            "    pass\n"
            'print("SENT_OK")\n'
        )
        res_a = agent_a.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "python", "arguments": {"code": code_a}},
            }
        )
        assert res_a is not None
        assert "SENT_OK" in res_a["result"]["content"][0]["text"]

        # Agent B picks up the peer steering via piggyback AND full detail read.
        res_b = agent_b.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            'with open("/mnt/inbox/wait", "r+") as f:\n'
                            '    f.write("2")\n'
                            "    msg = f.read()\n"
                            'assert "agent:agent-a" in msg and "schema ready" in msg, msg\n'
                            'print("RECV_OK")\n'
                        )
                    },
                },
            }
        )
        assert res_b is not None
        assert "RECV_OK" in res_b["result"]["content"][0]["text"]
    finally:
        agent_a.close()
        agent_b.close()


def test_mcp_and_acp_steer_jsonrpc_methods(tmp_path: Path) -> None:
    # 1. MCP request `rio/steer` is the only steering method on `rio mcp`.
    server = mcp.Server(tmp_path, tmp_path / "run1" / "out")
    try:
        notif_reply = server.handle(
            {
                "jsonrpc": "2.0",
                "method": "notifications/rio/steer",
                "params": {"sender": "orchestrator", "body": "ignored"},
            }
        )
        assert notif_reply is None
        req_reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "rio/steer",
                "params": {"sender": "human", "body": "prioritize tests"},
            }
        )
        assert req_reply is not None
        assert req_reply["result"]["ok"] is True
        events = server.inbox.list_events()
        assert [e.body for e in events] == ["prioritize tests"]
    finally:
        server.close()

    # 2. ACP `_rio/steer` request and notification deliver 0600 Maildir messages.
    out: list[dict[str, Any]] = []
    acp_srv = acp.Server(out.append, runs_root=tmp_path / "acp_runs", rio_home=tmp_path / "home")
    try:
        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": 1},
                }
            ).encode()
        )
        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {"cwd": str(tmp_path)},
                }
            ).encode()
        )
        sid = out[-1]["result"]["sessionId"]

        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "_rio/steer",
                    "params": {"sessionId": sid, "message": "switch to pytest"},
                }
            ).encode()
        )
        assert out[-1]["id"] == 3
        assert out[-1]["result"] == {"ok": True, "sessionId": sid}

        # Notification variant produces no reply but still delivers to the Maildir.
        count_before = len(out)
        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "method": "_rio/steer",
                    "params": {
                        "sessionId": sid,
                        "sender": "peer",
                        "source": "agent",
                        "body": "also check edge case",
                    },
                }
            ).encode()
        )
        assert len(out) == count_before

        maildir = tmp_path / "acp_runs" / sid / "inbox"
        for sub in ("tmp", "new", "cur"):
            assert (os.stat(maildir / sub).st_mode & 0o777) == 0o700
        messages = list((maildir / "new").iterdir())
        assert len(messages) == 2
        assert all((os.stat(m).st_mode & 0o777) == 0o600 for m in messages)
        inbox = EventInbox(tmp_path / "acp_runs" / sid, tmp_path, register=False)
        items = inbox.list_events()
        assert [e.body for e in items] == ["switch to pytest", "also check edge case"]

        # Unknown session rejected with -32602.
        acp_srv.receive(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "_rio/steer",
                    "params": {"sessionId": "missing", "message": "hi"},
                }
            ).encode()
        )
        assert out[-1]["error"]["code"] == -32602

        # Un-prefixed custom methods are not ACP extensions; they are unknown.
        for rid, old in ((5, "rio/steer"), (6, "session/steer")):
            acp_srv.receive(
                json.dumps(
                    {"jsonrpc": "2.0", "id": rid, "method": old, "params": {"sessionId": sid}}
                ).encode()
            )
            assert out[-1]["error"]["code"] == -32601

        # Unknown run rejected by send_steering.
        with pytest.raises(FileNotFoundError):
            send_steering(tmp_path / "acp_runs", "does-not-exist", "hi")
    finally:
        acp_srv.close()


def test_new_inbox_on_same_run_dir_does_not_redeliver(tmp_path: Path) -> None:
    """ACP reuses one run dir across turns; each turn opens a fresh inbox."""
    run_dir = tmp_path / "runs" / "session"
    first = EventInbox(run_dir, tmp_path)
    send_steering(tmp_path / "runs", "session", "delivered once")
    send_steering(tmp_path / "runs", "session", "acked once")
    delivered = first.drain_undelivered()
    assert [e.body for e in delivered] == ["delivered once", "acked once"]
    first.ack(delivered[1].id)
    first.close()

    second = EventInbox(run_dir, tmp_path)
    try:
        assert second.drain_undelivered() == []
        assert second.wait(1) == []
        assert [(e.body, e.status_label()) for e in second.list_events()] == [
            ("delivered once", "delivered"),
            ("acked once", "acked"),
        ]
        assert [e.id for e in second.list_events()] == [e.id for e in delivered]
        send_steering(tmp_path / "runs", "session", "new turn")
        assert [e.body for e in second.drain_undelivered()] == ["new turn"]
    finally:
        second.close()


def test_oversized_event_rejected_and_later_events_still_delivered(tmp_path: Path) -> None:
    run_dir = tmp_path / "runs" / "big"
    inbox = EventInbox(run_dir, tmp_path)
    try:
        with pytest.raises(ValueError, match="exceeds"):
            send_steering(tmp_path / "runs", "big", "x", data={"blob": "y" * (3 * 1024 * 1024)})
        send_steering(tmp_path / "runs", "big", "after the big one")
        assert [e.body for e in inbox.drain_undelivered()] == ["after the big one"]
        # Oversized MCP notification params are dropped; the capped body still arrives.
        inbox.push_mcp_notification("ci", "custom/event", {"blob": "y" * (1024 * 1024)})
        (event,) = inbox.drain_undelivered()
        assert event.data == {"server": "ci", "method": "custom/event"}
        assert event.body.startswith("custom/event: ")
    finally:
        inbox.close()


def test_run_liveness_uses_lock_not_pid(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    live = EventInbox(runs / "live", tmp_path, runs_root=runs)
    try:
        # A crashed run leaves run.json behind with a PID that is alive again (ours).
        stale = runs / "stale"
        stale.mkdir()
        (stale / "run.json").write_text(
            json.dumps(
                {"run_id": "stale", "pid": os.getpid(), "cwd": str(tmp_path), "started_at": "x"}
            )
        )
        assert [r.run_id for r in list_active_runs(runs)] == ["live"]
        with pytest.raises(OSError, match="already active"):
            EventInbox(runs / "live", tmp_path, runs_root=runs)
        assert send_steering(runs, "live", "hi") is True
        assert send_steering(runs, "stale", "queued") is False
    finally:
        live.close()
    assert list_active_runs(runs) == []
