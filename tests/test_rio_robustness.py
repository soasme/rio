"""Env filter false positives, literal snapshot pathspecs, MCP reconnect, re-auth, and ping."""

from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path
from typing import Any

from rio.mcp_client import McpClient, McpOAuth, McpServerConfig
from rio.shellenv import filter_env
from rio.snapshots import SnapshotStore


def test_default_secret_filter_keeps_git_identity_and_pwd() -> None:
    env = {
        "GIT_AUTHOR_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.com",
        "PWD": "/w",
        "GITHUB_AUTH": "secret",
        "API_KEY": "secret",
    }
    assert filter_env(env) == {
        "GIT_AUTHOR_NAME": "A",
        "GIT_COMMITTER_EMAIL": "a@example.com",
        "PWD": "/w",
    }


def test_snapshot_treats_file_names_as_literal_paths(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "node_modules").mkdir(parents=True)
    (work / "node_modules" / "dep.js").write_text("dep\n")
    (work / "*").write_text("star\n")
    (work / ":(foo)").write_text("magic\n")
    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create(label="literal")
    (work / "*").write_text("changed\n")
    (work / ":(foo)").unlink()
    store.finalize(rec.snapshot_id)
    res = store.restore(rec.snapshot_id)
    assert set(res.restored) == {"*", ":(foo)"}
    assert (work / "*").read_text() == "star\n"


CRASHING_STDIO_MCP = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
    else:
        result = {"content": [{"type": "text", "text": "ok"}], "isError": False}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\\n")
    sys.stdout.flush()
    if msg["method"] == "tools/call":
        sys.exit(0)
"""


def test_dead_stdio_server_reconnects(tmp_path: Path) -> None:
    script = tmp_path / "server.py"
    script.write_text(CRASHING_STDIO_MCP)
    client = McpClient({"s": McpServerConfig(command=sys.executable, args=[str(script)])})
    try:
        assert client.call("s.echo") == "ok"
        first = client.connections["s"]
        assert first.process is not None
        first.process.wait(timeout=5)
        assert client.call("s.echo") == "ok"
        assert client.connections["s"] is not first
    finally:
        client.close()


PINGING_STDIO_MCP = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": "srv-ping", "method": "ping"}) + "\\n")
        sys.stdout.flush()
        reply = json.loads(sys.stdin.readline())
        ok = reply.get("id") == "srv-ping" and reply.get("result") == {}
    else:
        result = {"content": [{"type": "text", "text": "pong" if ok else "none"}], "isError": False}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def test_client_answers_server_ping(tmp_path: Path) -> None:
    script = tmp_path / "server.py"
    script.write_text(PINGING_STDIO_MCP)
    client = McpClient({"s": McpServerConfig(command=sys.executable, args=[str(script)])})
    try:
        assert client.call("s.check") == "pong"
    finally:
        client.close()


def test_oauth_token_is_refreshed_after_expiry() -> None:
    state: dict[str, Any] = {"issued": 0, "valid": ""}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            assert isinstance(self.server, http.server.HTTPServer)
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if self.path == "/.well-known/oauth-protected-resource/mcp":
                body: dict[str, Any] = {
                    "resource": f"{origin}/mcp",
                    "authorization_servers": [origin],
                }
            elif self.path == "/.well-known/oauth-authorization-server":
                body = {
                    "issuer": origin,
                    "token_endpoint": f"{origin}/token",
                    "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            self._json(body)

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
            if self.path == "/token":
                state["issued"] += 1
                state["valid"] = f"tok-{state['issued']}"
                self._json({"access_token": state["valid"], "token_type": "Bearer"})
                return
            if self.headers.get("Authorization") != f"Bearer {state['valid']}":
                self.send_response(401)
                self.end_headers()
                return
            msg = json.loads(raw)
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            result: dict[str, Any] = (
                {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
                if msg["method"] == "initialize"
                else {"content": [{"type": "text", "text": state["valid"]}], "isError": False}
            )
            self._json({"jsonrpc": "2.0", "id": msg["id"], "result": result})

        def _json(self, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/mcp"
    client = McpClient(
        {"s": McpServerConfig(url=url, oauth=McpOAuth(client_id="c", client_secret="x"))}
    )
    try:
        assert client.call("s.who") == "tok-1"
        state["valid"] = "expired-everywhere"  # server rotates; the old token is now rejected
        assert client.call("s.who") == "tok-2"
    finally:
        client.close()
        httpd.shutdown()
