"""MCP extensions: OAuth Client Credentials, Tasks, and Skills."""

from __future__ import annotations

import base64
import http.server
import json
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from rio import mcp_client, tools
from rio.mcp import Server
from rio.mcp_client import TASKS_EXTENSION, McpClient, McpClientError, McpServerConfig
from rio.mcp_oauth import McpAuthError, McpOAuth, assertion, client_credentials_token
from rio.mcp_skills import SKILLS_EXTENSION, sha256_digest


def _decode_jwt(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    head, body, _ = token.split(".")

    def _load(part: str) -> dict[str, Any]:
        padded = part + "=" * (-len(part) % 4)
        return dict(json.loads(base64.urlsafe_b64decode(padded)))

    return _load(head), _load(body)


def test_oauth_client_credentials_basic_and_private_key_jwt(tmp_path: Path) -> None:
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_path = tmp_path / "client.pem"
    pem_path.write_bytes(
        rsa_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ec_key = ec.generate_private_key(ec.SECP256R1())
    ec_path = tmp_path / "ec.pem"
    ec_path.write_bytes(
        ec_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )

    state: dict[str, Any] = {"auth_method": "client_secret_basic", "seen": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            assert isinstance(self.server, http.server.HTTPServer)
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if self.path == "/.well-known/oauth-protected-resource/mcp":
                body = {
                    "resource": f"{origin}/mcp",
                    "authorization_servers": [origin],
                    "scopes_supported": ["mcp:read"],
                }
            elif self.path == "/.well-known/oauth-authorization-server":
                body = {
                    "issuer": origin,
                    "token_endpoint": f"{origin}/token",
                    "token_endpoint_auth_methods_supported": [state["auth_method"]],
                    "token_endpoint_auth_signing_alg_values_supported": ["RS256", "ES256"],
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            raw = json.dumps(body).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            if self.path == "/token":
                form = dict(urllib.parse.parse_qsl(raw))
                state["seen"].append((self.headers.get("Authorization"), form))
                resp = json.dumps({"access_token": "tok-123", "token_type": "Bearer"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp)
                return
            if self.headers.get("Authorization") != "Bearer tok-123":
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Bearer scope="mcp:read"')
                self.end_headers()
                return
            msg = json.loads(raw)
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            method = msg["method"]
            if method == "initialize":
                result: dict[str, Any] = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                }
            else:
                result = {"content": [{"type": "text", "text": "authorized-ok"}], "isError": False}
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        # 1. client_secret_basic end-to-end via McpClient HTTP 401 retry
        client = McpClient(
            {
                "secure": McpServerConfig(
                    url=url,
                    oauth=McpOAuth(client_id="cid", client_secret="csec"),
                )
            }
        )
        try:
            assert client.call("secure.ping") == "authorized-ok"
            auth_header, form = state["seen"][-1]
            assert auth_header is not None and auth_header.startswith("Basic ")
            assert form["grant_type"] == "client_credentials"
            assert form["resource"] == url
        finally:
            client.close()

        # 2. private_key_jwt with RSA
        state["auth_method"] = "private_key_jwt"
        oauth_jwt = McpOAuth(client_id="cid-jwt", private_key_file=str(pem_path), key_id="k1")
        token = client_credentials_token(url, oauth_jwt, 'Bearer scope="mcp:read"')
        assert token == "tok-123"
        _, jwt_form = state["seen"][-1]
        hdr, claims = _decode_jwt(jwt_form["client_assertion"])
        assert hdr == {"alg": "RS256", "typ": "JWT", "kid": "k1"}
        assert claims["iss"] == "cid-jwt" and claims["aud"] == f"http://127.0.0.1:{port}/token"

        # 3. private_key_jwt with EC P-256
        ec_jwt = assertion(
            McpOAuth(client_id="cid-ec", private_key_file=str(ec_path)),
            f"http://127.0.0.1:{port}/token",
            ["ES256"],
        )
        ec_hdr, _ = _decode_jwt(ec_jwt)
        assert ec_hdr["alg"] == "ES256"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oauth_rejects_insecure_non_loopback() -> None:
    with pytest.raises(McpAuthError, match="https"):
        client_credentials_token(
            "http://example.com/mcp",
            McpOAuth(client_id="c", client_secret="s"),
            "",
        )


def test_server_never_creates_tasks(tmp_path: Path) -> None:
    # rio negotiates 2025-06-18, where the tasks extension is undefined: tools/call is
    # always answered inline, even when the caller declares the extension.
    server = Server(tmp_path, tmp_path / "out")
    try:
        init = server.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        assert init is not None
        assert TASKS_EXTENSION not in init["result"]["capabilities"]["extensions"]
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {"code": "print(6 * 7)"},
                    "task": {"ttlMs": 1000},
                    "_meta": {
                        "io.modelcontextprotocol/clientCapabilities": {
                            "extensions": {TASKS_EXTENSION: {}}
                        }
                    },
                },
            }
        )
        assert reply is not None
        assert reply["result"].get("resultType") != "task"
        assert reply["result"]["content"][0]["text"].startswith("42\n[exit 0, ")
        for method in ("tasks/get", "tasks/cancel", "tasks/update"):
            resp = server.handle(
                {"jsonrpc": "2.0", "id": 2, "method": method, "params": {"taskId": "x"}}
            )
            assert resp is not None and resp["error"]["code"] == -32601
    finally:
        server.close()


FAKE_TASK_SERVER = """
import json, sys
polls = 0
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {
            "protocolVersion": "2025-06-18",
            "capabilities": {
                "tools": {},
                "extensions": {"io.modelcontextprotocol/tasks": {}},
            },
        }
    elif method == "tools/call":
        caps = msg["params"].get("_meta", {}).get("io.modelcontextprotocol/clientCapabilities", {})
        assert "io.modelcontextprotocol/tasks" in caps.get("extensions", {})
        result = {
            "resultType": "task",
            "taskId": "t-1",
            "status": "working",
            "createdAt": "2026-12-07T00:00:00Z",
            "lastUpdatedAt": "2026-12-07T00:00:00Z",
            "ttlMs": 60000,
            "pollIntervalMs": 10,
        }
    elif method == "tasks/get":
        polls += 1
        if polls < 2:
            result = {
                "resultType": "complete",
                "taskId": "t-1",
                "status": "working",
                "createdAt": "2026-12-07T00:00:00Z",
                "lastUpdatedAt": "2026-12-07T00:00:00Z",
                "ttlMs": 60000,
                "pollIntervalMs": 10,
            }
        else:
            result = {
                "resultType": "complete",
                "taskId": "t-1",
                "status": "completed",
                "createdAt": "2026-12-07T00:00:00Z",
                "lastUpdatedAt": "2026-12-07T00:00:01Z",
                "ttlMs": 60000,
                "result": {"content": [{"type": "text", "text": "task-done"}], "isError": False},
            }
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def test_mcp_client_polls_remote_task_transparently(tmp_path: Path) -> None:
    script = tmp_path / "task_server.py"
    script.write_text(FAKE_TASK_SERVER, encoding="utf-8")
    client = McpClient({"jobs": McpServerConfig(command=sys.executable, args=[str(script)])})
    try:
        assert client.call("jobs.build") == "task-done"
    finally:
        client.close()


SCRIPTED_TASK_SERVER = """
import json, sys, threading, time
mode, log = sys.argv[1], sys.argv[2]
lock = threading.Lock()

def send(msg):
    with lock:
        sys.stdout.write(json.dumps(msg) + "\\n")
        sys.stdout.flush()

def task(status):
    return {"taskId": "t-1", "status": status, "createdAt": "2026-12-07T00:00:00Z",
            "lastUpdatedAt": "2026-12-07T00:00:00Z", "ttlMs": 60000, "pollIntervalMs": 10}

def slow_reply(rid, delay):
    time.sleep(delay)
    send({"jsonrpc": "2.0", "id": rid,
          "result": {"content": [{"type": "text", "text": "slow-done"}]}})

for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    with open(log, "a") as f:
        f.write(json.dumps(msg) + "\\n")
    if "id" not in msg:
        continue
    method = msg["method"]
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
    elif method == "tools/call" and mode.startswith("slow"):
        delay = float(mode[len("slow"):])
        threading.Thread(target=slow_reply, args=(msg["id"], delay), daemon=True).start()
        continue
    elif method == "tools/call":
        result = {"resultType": "task", **task("working")}
    elif method == "tasks/get":
        status = "input_required" if mode == "input" else "working"
        result = {"resultType": "complete", **task(status)}
        if status == "input_required":
            result["inputRequests"] = {"q1": {"method": "elicitation/create", "params": {}}}
    else:
        result = {"resultType": "complete"}
    send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
"""


def _scripted_client(tmp_path: Path, mode: str) -> tuple[McpClient, Path]:
    script = tmp_path / "scripted_server.py"
    script.write_text(SCRIPTED_TASK_SERVER, encoding="utf-8")
    log = tmp_path / f"{mode}.log"
    log.touch()
    config = McpServerConfig(command=sys.executable, args=[str(script), mode, str(log)])
    return McpClient({"jobs": config}), log


def _logged(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def test_mcp_client_fails_fast_on_input_required_and_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_client, "TASK_POLL_TIMEOUT_S", 2.0)
    client, log = _scripted_client(tmp_path, "input")
    try:
        with pytest.raises(McpClientError, match="input_required"):
            client.call("jobs.build")
    finally:
        client.close()
    assert {"taskId": "t-1"} in [m["params"] for m in _logged(log) if m["method"] == "tasks/cancel"]


def test_mcp_client_cancels_remote_task_on_poll_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_client, "TASK_POLL_TIMEOUT_S", 0.3)
    client, log = _scripted_client(tmp_path, "working")
    try:
        with pytest.raises(McpClientError, match="timed out"):
            client.call("jobs.build")
    finally:
        client.close()
    assert "tasks/cancel" in [m["method"] for m in _logged(log)]


def test_stdio_tool_call_waits_past_request_timeout_within_call_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_client, "REQUEST_TIMEOUT_S", 0.3)
    client, _ = _scripted_client(tmp_path, "slow1.0")
    try:
        out = tools.run_code(
            'with open("/mnt/mcp/jobs/build", "r+") as f:\n'
            '    f.write("{}")\n'
            "    print(eval(f.read()))",
            10,
            tmp_path,
            tmp_path / "out.txt",
            mcp_client=client,
        )
    finally:
        client.close()
    assert out.startswith("slow-done\n[exit 0, ")


def test_stdio_tool_call_sends_cancelled_when_call_deadline_passes(tmp_path: Path) -> None:
    client, log = _scripted_client(tmp_path, "slow30")
    try:
        started = time.monotonic()
        tools.run_code(
            'with open("/mnt/mcp/jobs/build", "r+") as f:\n    f.write("{}")',
            1,
            tmp_path,
            tmp_path / "out.txt",
            mcp_client=client,
        )
        assert time.monotonic() - started < 10
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            msgs = _logged(log)
            if any(m["method"] == "notifications/cancelled" for m in msgs):
                break
            time.sleep(0.05)
    finally:
        client.close()
    call_id = next(m["id"] for m in msgs if m["method"] == "tools/call")
    cancelled = [m["params"] for m in msgs if m["method"] == "notifications/cancelled"]
    assert cancelled and cancelled[0]["requestId"] == call_id


def test_http_task_requests_carry_routing_headers() -> None:
    seen: list[tuple[str, str | None, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            seen.append(
                (msg["method"], self.headers.get("Mcp-Method"), self.headers.get("Mcp-Name"))
            )
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            task = {
                "taskId": "t-9",
                "createdAt": "2026-12-07T00:00:00Z",
                "lastUpdatedAt": "2026-12-07T00:00:00Z",
                "ttlMs": 60000,
                "pollIntervalMs": 10,
            }
            if msg["method"] == "tools/call":
                result: dict[str, Any] = {"resultType": "task", "status": "working", **task}
            elif msg["method"] == "tasks/get":
                result = {
                    "resultType": "complete",
                    "status": "completed",
                    "result": {"content": [{"type": "text", "text": "ok"}]},
                    **task,
                }
            else:
                result = {"protocolVersion": "2025-06-18", "capabilities": {}}
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_address[1]}/mcp"
    client = McpClient({"web": McpServerConfig(url=url)})
    try:
        assert client.call("web.build") == "ok"
    finally:
        client.close()
        httpd.shutdown()
    assert ("tasks/get", "tasks/get", "t-9") in seen
    assert ("tools/call", "tools/call", "build") in seen
    assert ("initialize", "initialize", None) in seen


def test_skills_extension_server_client_and_codemode(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".agents" / "skills" / "git-flow"
    (skill_dir / "examples").mkdir(parents=True)
    skill_md = "---\nname: git-flow\ndescription: Branching conventions\n---\nUse short branches.\n"
    (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
    (skill_dir / "examples" / "note.md").write_text("example body\n", encoding="utf-8")

    # End-to-end: connect McpClient to a live `rio mcp` subprocess serving these skills!
    client = McpClient(
        {
            "local": McpServerConfig(
                command=sys.executable,
                args=["-m", "rio", "mcp", "--cwd", str(tmp_path), "--out", str(tmp_path / "o")],
            )
        }
    )
    try:
        found = client.skills("branching")
        assert len(found) == 1
        assert found[0]["uri"] == "skill://git-flow/SKILL.md"
        assert found[0]["name"] == "git-flow"

        children = client.read_skill_dir("local", "skill://git-flow")
        assert {c["name"]: c["mimeType"] for c in children} == {
            "SKILL.md": "text/markdown",
            "examples": "inode/directory",
        }

        # Read through Small Python codemode via open("/mnt/skills/...")!
        out = tools.run_code(
            'idx = open("/mnt/skills/").read()\n'
            'assert "local/git-flow/SKILL.md" in idx\n'
            'body = open("/mnt/skills/local/git-flow/SKILL.md").read()\n'
            "print(body.splitlines()[-1])",
            10,
            tmp_path,
            tmp_path / "codemode.txt",
            mcp_client=client,
        )
        assert out.startswith("Use short branches.\n[exit 0, ")

        # Tampering after listing (same size) causes SHA-256 digest mismatch rejection.
        tampered = skill_md.replace("short", "tight")
        (skill_dir / "SKILL.md").write_text(tampered, encoding="utf-8")
        assert (
            sha256_digest(tampered.encode())
            != client.skill_digests[("local", "skill://git-flow/SKILL.md")]
        )
        with pytest.raises(McpClientError, match="digest mismatch"):
            client.read_skill("local", "skill://git-flow/SKILL.md")
    finally:
        client.close()


def test_skills_server_unknown_uris_return_invalid_params(tmp_path: Path) -> None:
    server = Server(tmp_path, tmp_path / "out")
    try:
        disc = server.handle({"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}})
        assert disc is not None
        assert disc["result"]["capabilities"]["extensions"][SKILLS_EXTENSION] == {
            "directoryRead": True
        }
        for method in ("skills/get", "resources/read", "resources/directory/read"):
            resp = server.handle(
                {"jsonrpc": "2.0", "id": 2, "method": method, "params": {"uri": "skill://nope"}}
            )
            assert resp is not None and resp["error"]["code"] == -32602
    finally:
        server.close()
