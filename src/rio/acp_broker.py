"""In-memory ``0600`` Unix socket broker for ACP per-session MCP specs and tool events."""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import secrets
import shutil
import socket
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from rio.mcp_client import McpServerConfig

MAX_BROKER_REQUEST_BYTES = 256 * 1024
_TOOL_KINDS = frozenset(
    {
        "read",
        "edit",
        "delete",
        "move",
        "search",
        "execute",
        "think",
        "fetch",
        "switch_mode",
        "other",
    }
)
_TOOL_STATUSES = frozenset({"pending", "in_progress", "completed", "failed"})


def _sanitize_tool_event(raw: Any) -> dict[str, Any] | None:
    """Validate and whitelist one ``tool_call`` or ``tool_call_update`` payload."""
    if not isinstance(raw, dict):
        return None
    update_type = raw.get("sessionUpdate")
    if update_type not in ("tool_call", "tool_call_update"):
        return None
    tool_call_id = raw.get("toolCallId")
    if (
        not isinstance(tool_call_id, str)
        or not tool_call_id
        or len(tool_call_id) > 128
        or "\x00" in tool_call_id
    ):
        return None
    clean: dict[str, Any] = {"sessionUpdate": update_type, "toolCallId": tool_call_id}
    title = raw.get("title")
    if update_type == "tool_call":
        if not isinstance(title, str) or not title or "\x00" in title:
            return None
        clean["title"] = title[:256]
    elif isinstance(title, str) and title and "\x00" not in title:
        clean["title"] = title[:256]
    kind = raw.get("kind")
    if kind is not None:
        if not isinstance(kind, str) or kind not in _TOOL_KINDS:
            return None
        clean["kind"] = kind
    status = raw.get("status")
    if status is not None:
        if not isinstance(status, str) or status not in _TOOL_STATUSES:
            return None
        clean["status"] = status
    content = raw.get("content")
    if content is not None:
        if not isinstance(content, list):
            return None
        clean_content: list[dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "content":
                return None
            inner = item.get("content")
            if (
                not isinstance(inner, dict)
                or inner.get("type") != "text"
                or not isinstance(inner.get("text"), str)
            ):
                return None
            clean_content.append(
                {"type": "content", "content": {"type": "text", "text": inner["text"]}}
            )
        clean["content"] = clean_content
    if "rawInput" in raw:
        clean["rawInput"] = raw["rawInput"]
    if "rawOutput" in raw:
        clean["rawOutput"] = raw["rawOutput"]
    return clean


class _McpSocketBroker:
    """In-memory ``0600`` Unix socket serving session MCP specs and receiving tool events."""

    def __init__(
        self,
        servers: dict[str, McpServerConfig],
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.token = secrets.token_hex(32)
        self._on_event = on_event
        payload = {
            "mcpServers": {
                name: config.model_dump(exclude_none=True, exclude={"literal"})
                for name, config in servers.items()
            }
        }
        self._payload_bytes = (json.dumps(payload) + "\n").encode("utf-8")
        # Short path under /tmp to stay well within macOS's 104-byte AF_UNIX limit.
        self._dir = Path(tempfile.mkdtemp(prefix="rio-mcp-"))
        os.chmod(self._dir, 0o700)
        self.path = self._dir / "s.sock"
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.path))
        os.chmod(self.path, 0o600)
        self._sock.listen(16)
        self._sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._serve, name="rio-acp-mcp-broker", daemon=True
        )
        self._thread.start()

    def set_on_event(self, callback: Callable[[dict[str, Any]], None] | None) -> None:
        self._on_event = callback

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(2.0)
                try:
                    raw = b""
                    while b"\n" not in raw and len(raw) < MAX_BROKER_REQUEST_BYTES:
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        raw += chunk
                    msg = json.loads(raw.decode("utf-8"))
                    provided = msg.get("token") if isinstance(msg, dict) else None
                except (OSError, UnicodeDecodeError, ValueError):
                    msg = None
                    provided = None
                if not isinstance(provided, str) or not hmac.compare_digest(provided, self.token):
                    with contextlib.suppress(OSError):
                        conn.sendall(b'{"error":"unauthorized"}\n')
                    continue
                action = msg.get("action", "get_servers") if isinstance(msg, dict) else None
                if action == "get_servers":
                    with contextlib.suppress(OSError):
                        conn.sendall(self._payload_bytes)
                elif action == "event":
                    raw_event = msg.get("event") if isinstance(msg, dict) else None
                    clean = _sanitize_tool_event(raw_event)
                    if clean is None:
                        with contextlib.suppress(OSError):
                            conn.sendall(b'{"error":"invalid event"}\n')
                        continue
                    cb = self._on_event
                    if cb is not None:
                        with contextlib.suppress(Exception):
                            cb(clean)
                    with contextlib.suppress(OSError):
                        conn.sendall(b'{"ok":true}\n')
                else:
                    with contextlib.suppress(OSError):
                        conn.sendall(b'{"error":"unknown action"}\n')

    def close(self) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(timeout=2)
        shutil.rmtree(self._dir, ignore_errors=True)
