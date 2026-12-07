"""A stdio MCP server that exposes Rio's Small Python codemode tool to any agent CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from rio import tools
from rio.mcp_client import McpClient, McpServerConfig
from rio.version import current_version

PROTOCOL_VERSION = "2025-06-18"


class Server:
    """Answer MCP JSON-RPC requests; each codemode call writes its full output to ``out``."""

    def __init__(
        self,
        cwd: Path,
        out: Path,
        servers: dict[str, McpServerConfig] | None = None,
    ) -> None:
        self.cwd = cwd
        self.out = out
        self.calls = 0
        self.mcp_client = McpClient(servers or {})

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Return the response to one message, or ``None`` for a notification."""
        if "id" not in message:
            return None
        method = message.get("method")
        params = message.get("params") or {}
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "rio", "version": current_version()},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [tools.PYTHON]}
        elif method == "tools/call":
            result = self._call(params)
        else:
            return _error(message["id"], -32601, f"Method not found: {method}")
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, args = params.get("name"), params.get("arguments") or {}
        if name != "python":
            text, error = f"unknown tool {name}", True
        else:
            self.calls += 1
            self.out.mkdir(parents=True, exist_ok=True)
            text, error = tools.call(
                args, self.cwd, self.out / f"{self.calls:04d}.txt", mcp_client=self.mcp_client
            )
        return {"content": [{"type": "text", "text": text}], "isError": error}

    def close(self) -> None:
        """Close any lazily opened external MCP server connections."""
        self.mcp_client.close()


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def serve(server: Server, reader: TextIO = sys.stdin, writer: TextIO = sys.stdout) -> None:
    """Serve newline-delimited JSON-RPC until the client closes stdin."""
    try:
        for line in reader:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("expected a JSON object")
            except ValueError as exc:
                response: dict[str, Any] | None = _error(None, -32700, f"Parse error: {exc}")
            else:
                response = server.handle(message)
            if response is not None:
                writer.write(json.dumps(response) + "\n")
                writer.flush()
    finally:
        server.close()
