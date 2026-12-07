"""External MCP client for codemode: stdio and Streamable HTTP, stdlib only.

Configured servers live in ``~/.rio/mcp.json`` and ``<cwd>/.mcp.json`` in the
``mcpServers`` format (project entries override global entries by name).
Per-session servers from ACP are merged with literal values (no env expansion)
and cannot collide with configured server names.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

PROTOCOL_VERSION = "2025-06-18"
HTTP_TIMEOUT_S = 60.0
SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class McpClientError(RuntimeError):
    """An external MCP server failed or returned a tool error."""


def valid_server_name(name: str) -> bool:
    """Whether ``name`` is a valid external MCP server identifier."""
    return bool(SERVER_NAME_RE.fullmatch(name))


def expand_env(value: str) -> str:
    """Expand ``${NAME}`` from the environment; unset variables become empty."""
    return _ENV_VAR_RE.sub(lambda match: os.environ.get(match.group(1), ""), value)


class McpServerConfig(BaseModel):
    """One external MCP server: a stdio ``command`` or a Streamable HTTP ``url``."""

    model_config = ConfigDict(extra="ignore")

    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    literal: bool = False

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("MCP HTTP server url must start with http:// or https://")
        return value

    def resolved_env(self) -> dict[str, str]:
        """Environment overrides for a stdio server."""
        transform = (lambda v: v) if self.literal else expand_env
        return {key: transform(val) for key, val in self.env.items()}

    def resolved_headers(self) -> dict[str, str]:
        """HTTP headers for a Streamable HTTP server."""
        transform = (lambda v: v) if self.literal else expand_env
        return {key: transform(val) for key, val in self.headers.items()}


def _read_config_file(path: Path, *, literal: bool) -> dict[str, McpServerConfig]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    entries = raw.get("mcpServers", {})
    if not isinstance(entries, dict):
        raise ValueError(f"Expected mcpServers object in {path}")
    loaded: dict[str, McpServerConfig] = {}
    for name, entry in entries.items():
        if not isinstance(name, str) or not valid_server_name(name):
            raise ValueError(f"Invalid MCP server name: {name!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"MCP server {name!r} must be a JSON object")
        config = McpServerConfig.model_validate({**entry, "literal": literal})
        if bool(config.command) == bool(config.url):
            raise ValueError(f"MCP server {name!r} must specify exactly one of command or url")
        loaded[name] = config
    return loaded


def load_servers(
    cwd: Path,
    home: Path | None = None,
    session_config: Path | None = None,
) -> dict[str, McpServerConfig]:
    """Load global, project, and optional ACP session MCP server configurations.

    Project entries override global entries by name. Session entries use literal
    values and cannot collide with configured global/project names.
    """
    rio_home = home or (Path.home() / ".rio")
    servers: dict[str, McpServerConfig] = {}
    for path in (rio_home / "mcp.json", cwd / ".mcp.json"):
        if path.is_file():
            servers.update(_read_config_file(path, literal=False))
    if session_config is not None and session_config.is_file():
        session_servers = _read_config_file(session_config, literal=True)
        overlap = sorted(servers.keys() & session_servers.keys())
        if overlap:
            raise ValueError(f"Session MCP servers collide with configured servers: {overlap}")
        servers.update(session_servers)
    return servers


class _Connection:
    """One initialized MCP session over stdio or Streamable HTTP."""

    def __init__(self, name: str, config: McpServerConfig) -> None:
        self.name = name
        self.config = config
        self.next_id = 0
        self.process: subprocess.Popen[bytes] | None = None
        self.session_id: str | None = None
        if config.command:
            env = {**os.environ, **config.resolved_env()}
            argv = [config.command, *config.args]
            try:
                self.process = subprocess.Popen(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=env,
                    cwd=config.cwd or None,
                )
            except OSError as exc:
                raise McpClientError(
                    f"{name}: could not start server ({exc.strerror or exc})"
                ) from None
        elif not config.url:
            raise McpClientError(f"{name}: server needs command or url")
        self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "rio", "version": "0"},
            },
        )
        self._notify("notifications/initialized")

    def _notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method}, expect_reply=False)

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        for reply in self._send(message, expect_reply=True):
            if reply.get("id") == self.next_id:
                if "error" in reply:
                    err = reply["error"]
                    detail = err.get("message", err) if isinstance(err, dict) else err
                    raise McpClientError(f"{self.name}: {detail}")
                result = reply.get("result", {})
                return result if isinstance(result, dict) else {}
        raise McpClientError(f"{self.name}: no response to {method}")

    def _send(self, message: dict[str, Any], *, expect_reply: bool) -> list[dict[str, Any]]:
        payload = json.dumps(message)
        if self.process is not None:
            return self._send_stdio(payload, expect_reply=expect_reply)
        return self._send_http(payload)

    def _send_stdio(self, payload: str, *, expect_reply: bool) -> list[dict[str, Any]]:
        assert self.process is not None
        assert self.process.stdin is not None and self.process.stdout is not None
        try:
            self.process.stdin.write(payload.encode("utf-8") + b"\n")
            self.process.stdin.flush()
        except OSError as exc:
            raise McpClientError(f"{self.name}: server exited") from exc
        if not expect_reply:
            return []
        replies: list[dict[str, Any]] = []
        while line := self.process.stdout.readline():
            if not line.strip():
                continue
            try:
                reply = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise McpClientError(f"{self.name}: invalid JSON from server") from exc
            if isinstance(reply, dict):
                replies.append(reply)
                if "id" in reply and "method" not in reply:
                    return replies
        raise McpClientError(f"{self.name}: server exited")

    def _send_http(self, payload: str) -> list[dict[str, Any]]:
        assert self.config.url is not None
        headers = {
            **self.config.resolved_headers(),
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        req = urllib.request.Request(
            self.config.url,
            data=payload.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
                status = resp.status
                content_type = resp.headers.get("Content-Type", "")
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise McpClientError(f"{self.name}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError, TimeoutError):
            # Sanitized: never echo URLs or headers that may contain secrets.
            raise McpClientError(f"{self.name}: HTTP transport failed") from None
        if status >= 400:
            raise McpClientError(f"{self.name}: HTTP {status}")
        if "text/event-stream" in content_type:
            return _parse_sse(body)
        if not body.strip():
            return []
        try:
            parsed = json.loads(body)
        except ValueError as exc:
            raise McpClientError(f"{self.name}: invalid JSON response") from exc
        return [parsed] if isinstance(parsed, dict) else []

    def tools(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        while True:
            result = self.request("tools/list", params)
            items = result.get("tools", [])
            if isinstance(items, list):
                found.extend(item for item in items if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                return found
            params = {"cursor": cursor}

    def close(self) -> None:
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            self.process = None


def _parse_sse(body: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for line in body.splitlines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data:
                parsed = json.loads(data)
                if isinstance(parsed, dict):
                    messages.append(parsed)
    return messages


class McpClient:
    """Lazily connected external MCP servers for one codemode MCP server session."""

    def __init__(self, servers: dict[str, McpServerConfig]) -> None:
        self.servers = dict(servers)
        self.connections: dict[str, _Connection] = {}
        self.closed = False

    def _connect(self, name: str) -> _Connection:
        if self.closed:
            raise McpClientError("MCP client is closed")
        if name not in self.connections:
            if name not in self.servers:
                raise McpClientError(f"Unknown MCP server: {name}")
            self.connections[name] = _Connection(name, self.servers[name])
        return self.connections[name]

    def tools(self, query: str = "") -> list[dict[str, Any]]:
        """Return ``server.tool`` metadata matching every query word."""
        words = query.lower().split()
        found: list[dict[str, Any]] = []
        for server_name in sorted(self.servers):
            for tool in self._connect(server_name).tools():
                tool_name = str(tool.get("name", ""))
                entry = {
                    "name": f"{server_name}.{tool_name}",
                    "description": str(tool.get("description", "")),
                    "input_schema": tool.get("inputSchema", {}),
                }
                haystack = f"{entry['name']} {entry['description']}".lower()
                if all(word in haystack for word in words):
                    found.append(entry)
        return found

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        """Call ``server.tool``; return structured content, joined text, or content blocks."""
        server_name, _, tool_name = name.partition(".")
        if not tool_name:
            raise McpClientError(f"MCP tool name must be server.tool: {name}")
        result = self._connect(server_name).request(
            "tools/call", {"name": tool_name, "arguments": args or {}}
        )
        content = result.get("content", [])
        blocks = content if isinstance(content, list) else []
        if result.get("isError"):
            raise McpClientError(_join_text(blocks) or f"{name} failed")
        if result.get("structuredContent") is not None:
            return result["structuredContent"]
        if blocks and all(isinstance(b, dict) and b.get("type") == "text" for b in blocks):
            return _join_text(blocks)
        return blocks

    def close(self) -> None:
        self.closed = True
        for connection in self.connections.values():
            connection.close()
        self.connections.clear()


def _join_text(blocks: list[Any]) -> str:
    return "\n".join(
        str(block.get("text", ""))
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )
