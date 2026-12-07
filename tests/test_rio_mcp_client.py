"""External MCP client: stdio, Streamable HTTP (JSON and SSE), config merging, and codemode."""

from __future__ import annotations

import http.server
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from rio import tools
from rio.mcp_client import McpClient, McpClientError, McpServerConfig, load_servers

FAKE_STDIO_SERVER = """
import json, os, sys
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": "echo",
                    "description": "Echo text and env",
                    "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
                }
            ]
        }
    elif method == "tools/call":
        args = msg["params"]["arguments"]
        text = args.get("text", "") + ":" + os.environ.get("TOKEN", "")
        result = {"content": [{"type": "text", "text": text}], "isError": False}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def test_stdio_server_through_codemode(tmp_path: Path) -> None:
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_STDIO_SERVER, encoding="utf-8")
    client = McpClient(
        {
            "demo": McpServerConfig(
                command=sys.executable,
                args=[str(script)],
                env={"TOKEN": "secret-val"},
                literal=True,
            )
        }
    )
    try:
        output = tools.run_code(
            'listing = open("/rio/mcp/demo/").read()\n'
            'assert "echo" in listing\n'
            'with open("/rio/mcp/demo/echo", "r+") as f:\n'
            '    f.write(repr({"text": "hi"}))\n'
            "    print(eval(f.read()))",
            10,
            tmp_path,
            tmp_path / "out.txt",
            mcp_client=client,
        )
        assert output.startswith("hi:secret-val\n[exit 0, ")
    finally:
        client.close()


def test_streamable_http_json_and_sse(tmp_path: Path) -> None:
    seen_headers: list[tuple[str | None, str | None]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_headers.append(
                (self.headers.get("Authorization"), self.headers.get("Mcp-Session-Id"))
            )
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            method = msg["method"]
            if method == "initialize":
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "sess-1")
                self.end_headers()
                self.wfile.write(body)
            elif method == "tools/call":
                payload = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": msg["id"],
                        "result": {"structuredContent": {"sum": 7}, "content": []},
                    }
                )
                sse = f"event: message\ndata: {payload}\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(sse)

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    client = McpClient(
        {
            "calc": McpServerConfig(
                url=f"http://127.0.0.1:{port}/mcp",
                headers={"Authorization": "Bearer ${NO_EXPAND}"},
                literal=True,
            )
        }
    )
    try:
        assert client.call("calc.add", {"a": 3, "b": 4}) == {"sum": 7}
        assert seen_headers[0] == ("Bearer ${NO_EXPAND}", None)
        assert seen_headers[-1] == ("Bearer ${NO_EXPAND}", "sess-1")
    finally:
        client.close()
        httpd.shutdown()
        httpd.server_close()


def test_load_servers_precedence_env_expansion_and_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_TOK", "expanded-token")
    home = tmp_path / "home"
    cwd = tmp_path / "proj"
    home.mkdir()
    cwd.mkdir()
    (home / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "shared": {"url": "https://global.example/mcp"},
                    "global_only": {
                        "url": "https://g.example/mcp",
                        "headers": {"Authorization": "Bearer ${API_TOK}"},
                    },
                }
            }
        )
    )
    (cwd / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"shared": {"command": "echo", "args": ["local"]}}})
    )
    session = tmp_path / "acp-mcp.json"
    session.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "sess": {
                        "url": "http://127.0.0.1:9999/mcp",
                        "headers": {"X-Tok": "${API_TOK}"},
                    }
                }
            }
        )
    )
    loaded = load_servers(cwd, home=home, session_config=session)
    assert loaded["shared"].command == "echo"
    assert loaded["global_only"].resolved_headers() == {"Authorization": "Bearer expanded-token"}
    # Session servers stay literal (never expand host env vars).
    assert loaded["sess"].resolved_headers() == {"X-Tok": "${API_TOK}"}

    # Colliding session server name is rejected.
    bad_session = tmp_path / "bad.json"
    bad_session.write_text(json.dumps({"mcpServers": {"shared": {"command": "true"}}}))
    with pytest.raises(ValueError, match="collide"):
        load_servers(cwd, home=home, session_config=bad_session)


def test_unknown_server_and_closed_client_fail_closed() -> None:
    client = McpClient({})
    with pytest.raises(McpClientError, match="Unknown MCP server"):
        client.call("missing.tool")
    client.close()
    with pytest.raises(McpClientError, match="closed"):
        client.call("missing.tool")
