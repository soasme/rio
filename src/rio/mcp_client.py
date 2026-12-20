"""External MCP client for codemode: stdio and Streamable HTTP, stdlib + OAuth.

Supports:
- ``io.modelcontextprotocol/oauth-client-credentials`` (client secret and ``private_key_jwt``)
- ``io.modelcontextprotocol/tasks`` (2026-07-28 revision, client side only: task results
  are polled with ``tasks/get`` and abandoned tasks get ``tasks/cancel``)
- ``io.modelcontextprotocol/skills`` (``skills/list``, ``skills/get``, digest-verified reads,
  and gated ``resources/directory/read``)

Configured servers come from the user's own ``~/.config/rio/mcp.json`` and
``<cwd>/.mcp.json``. Per-session servers from ACP travel over a private
token-authenticated Unix domain socket with literal values (no env expansion) and
cannot collide with configured server names.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from rio._util import CallScope, config_dir, kill_process_group
from rio.mcp_oauth import (
    _NO_REDIRECT_OPENER,
    McpAuthError,
    McpOAuth,
    client_credentials_token,
)
from rio.mcp_skills import SKILLS_EXTENSION, verify_digest

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext

PROTOCOL_VERSION = "2025-06-18"
TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
REQUEST_TIMEOUT_S = 60.0
TASK_POLL_TIMEOUT_S = 300.0
CANCEL_TIMEOUT_S = 5.0
MAX_HTTP_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_STDIO_LINE_BYTES = 16 * 1024 * 1024
MAX_PAGINATION_PAGES = 100
SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class McpClientError(RuntimeError):
    """An external MCP server failed or returned a tool error."""


class _GaveUp(McpClientError):
    """Rio stopped waiting for a reply (timeout or cancel); the server may still be working."""


def valid_server_name(name: str) -> bool:
    """Whether ``name`` is a valid external MCP server identifier."""
    return bool(SERVER_NAME_RE.fullmatch(name))


def valid_http_url(url: str) -> bool:
    """Whether ``url`` is a safe HTTP(S) URL without userinfo, fragments, or port 0."""
    if "\x00" in url or "\r" in url or "\n" in url:
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme in ("http", "https")
        and bool(parsed.hostname)
        and not parsed.fragment
        and parsed.username is None
        and parsed.password is None
        and port != 0
    )


def valid_http_header(name: str, value: str) -> bool:
    """Whether an HTTP header name/value pair is RFC 7230 token-safe and CRLF-free."""
    return (
        bool(HEADER_NAME_RE.fullmatch(name))
        and "\r" not in value
        and "\n" not in value
        and "\x00" not in value
    )


def expand_env(value: str) -> str:
    """Expand ``${NAME}`` from the environment; unset variables become empty."""
    return _ENV_VAR_RE.sub(lambda match: os.environ.get(match.group(1), ""), value)


@dataclass
class McpServerConfig:
    """One external MCP server: a stdio ``command`` or a Streamable HTTP ``url``."""

    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    oauth: McpOAuth | None = None
    literal: bool = False

    def __post_init__(self) -> None:
        if self.command is not None and not isinstance(self.command, str):
            raise ValueError("MCP server command must be a string")
        if self.cwd is not None and not isinstance(self.cwd, str):
            raise ValueError("MCP server cwd must be a string")
        if not isinstance(self.args, list) or not all(isinstance(a, str) for a in self.args):
            raise ValueError("MCP server args must be a list of strings")
        if self.url is not None and (not isinstance(self.url, str) or not valid_http_url(self.url)):
            raise ValueError(
                "MCP HTTP server url must be http:// or https:// without userinfo or fragments"
            )
        if not isinstance(self.headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in self.headers.items()
        ):
            raise ValueError("MCP server headers must be a dict of string pairs")
        for name, val in self.headers.items():
            if not valid_http_header(name, val):
                raise ValueError(f"Invalid MCP HTTP header: {name!r}")
        if not isinstance(self.env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in self.env.items()
        ):
            raise ValueError("MCP server env must be a dict of string pairs")
        for name, val in self.env.items():
            if not name or "\x00" in name or "\x00" in val:
                raise ValueError(f"Invalid MCP env entry: {name!r}")
        if self.oauth is not None and not isinstance(self.oauth, McpOAuth):
            raise ValueError("MCP server oauth must be an McpOAuth instance")
        if not isinstance(self.literal, bool):
            raise ValueError("MCP server literal must be a boolean")
        if bool(self.command) == bool(self.url):
            raise ValueError("MCP server needs exactly one of 'command' or 'url'")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> McpServerConfig:
        raw_oauth = data.get("oauth")
        if raw_oauth is None or isinstance(raw_oauth, McpOAuth):
            oauth = raw_oauth
        elif isinstance(raw_oauth, Mapping):
            oauth = McpOAuth.from_dict(raw_oauth)
        else:
            raise ValueError("MCP server oauth must be an object")
        args = data.get("args", [])
        env = data.get("env", {})
        headers = data.get("headers", {})
        return cls(
            command=data.get("command"),
            args=list(args) if isinstance(args, list) else args,
            env=dict(env) if isinstance(env, dict) else env,
            cwd=data.get("cwd"),
            url=data.get("url"),
            headers=dict(headers) if isinstance(headers, dict) else headers,
            oauth=oauth,
            literal=data.get("literal", False),
        )

    def to_wire(self) -> dict[str, Any]:
        """Serialize server config for broker transport (omitting None values and ``literal``)."""
        out: dict[str, Any] = {}
        if self.command is not None:
            out["command"] = self.command
        if self.args:
            out["args"] = list(self.args)
        if self.env:
            out["env"] = dict(self.env)
        if self.cwd is not None:
            out["cwd"] = self.cwd
        if self.url is not None:
            out["url"] = self.url
        if self.headers:
            out["headers"] = dict(self.headers)
        if self.oauth is not None:
            out["oauth"] = self.oauth.to_dict()
        return out

    def resolved_env(self) -> dict[str, str]:
        """Environment overrides for a stdio server."""
        transform = (lambda v: v) if self.literal else expand_env
        return {key: transform(val) for key, val in self.env.items()}

    def resolved_headers(self) -> dict[str, str]:
        """HTTP headers for a Streamable HTTP server."""
        transform = (lambda v: v) if self.literal else expand_env
        resolved = {key: transform(val) for key, val in self.headers.items()}
        for key, val in resolved.items():
            if not valid_http_header(key, val):
                raise McpClientError(f"Invalid expanded MCP HTTP header: {key!r}")
        return resolved

    def resolved_oauth(self) -> McpOAuth | None:
        """OAuth config with ``${VAR}`` expanded unless ``literal=True``."""
        if self.oauth is None or self.literal:
            return self.oauth
        return McpOAuth(
            client_id=expand_env(self.oauth.client_id),
            client_secret=(
                expand_env(self.oauth.client_secret)
                if self.oauth.client_secret is not None
                else None
            ),
            private_key_file=(
                expand_env(self.oauth.private_key_file)
                if self.oauth.private_key_file is not None
                else None
            ),
            key_id=expand_env(self.oauth.key_id) if self.oauth.key_id is not None else None,
            scope=expand_env(self.oauth.scope) if self.oauth.scope is not None else None,
        )


def _parse_servers_dict(raw: Any, *, literal: bool, source: str) -> dict[str, McpServerConfig]:
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {source}")
    entries = raw.get("mcpServers", {})
    if not isinstance(entries, dict):
        raise ValueError(f"Expected mcpServers object in {source}")
    loaded: dict[str, McpServerConfig] = {}
    for name, entry in entries.items():
        if not isinstance(name, str) or not valid_server_name(name):
            raise ValueError(f"Invalid MCP server name: {name!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"MCP server {name!r} must be a JSON object")
        config = McpServerConfig.from_dict({**entry, "literal": literal})
        if bool(config.command) == bool(config.url):
            raise ValueError(f"MCP server {name!r} must specify exactly one of command or url")
        loaded[name] = config
    return loaded


def _read_config_file(path: Path, *, literal: bool) -> dict[str, McpServerConfig]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    return _parse_servers_dict(raw, literal=literal, source=str(path))


def project_mcp_configs(cwd: Path, explicit: Sequence[Path | str] = ()) -> list[Path | str]:
    """Return ``explicit`` configs, or ``<cwd>/.mcp.json`` when none are given and it exists."""
    if explicit:
        return list(explicit)
    project = cwd / ".mcp.json"
    return [project] if project.is_file() else []


def load_servers(
    home: Path | None = None,
    *,
    session_servers: dict[str, McpServerConfig] | None = None,
    extra_configs: Sequence[Path | str] = (),
    cwd: Path | None = None,
) -> dict[str, McpServerConfig]:
    """Load MCP servers from ``~/.config/rio/mcp.json``, project configs, and optional
    ACP session servers.

    With ``cwd``, ``<cwd>/.mcp.json`` is loaded unless ``extra_configs`` (``--mcp-config``)
    names the configs to use instead. Collisions across sources are rejected fail-closed.
    """
    if cwd is not None:
        extra_configs = project_mcp_configs(cwd, extra_configs)
    rio_home = home or config_dir()
    servers: dict[str, McpServerConfig] = {}
    seen_paths: set[Path] = set()
    user_config = (rio_home / "mcp.json").resolve()
    if user_config.is_file():
        seen_paths.add(user_config)
        servers.update(_read_config_file(user_config, literal=False))
    for raw_path in extra_configs:
        resolved = Path(raw_path).expanduser().resolve()
        if resolved in seen_paths:
            continue
        if not resolved.is_file():
            raise ValueError(f"MCP config file does not exist: {resolved}")
        seen_paths.add(resolved)
        loaded = _read_config_file(resolved, literal=False)
        overlap = sorted(servers.keys() & loaded.keys())
        if overlap:
            raise ValueError(f"MCP server name collision in {resolved}: {overlap}")
        servers.update(loaded)
    if session_servers:
        overlap = sorted(servers.keys() & session_servers.keys())
        if overlap:
            raise ValueError(f"Session MCP servers collide with configured servers: {overlap}")
        servers.update(session_servers)
    return servers


NotificationCallback = Callable[[str, str, dict[str, Any]], None]


class _Connection:
    """One initialized MCP session over stdio or Streamable HTTP with live event notifications."""

    def __init__(
        self,
        name: str,
        config: McpServerConfig,
        *,
        on_notification: NotificationCallback | None = None,
        cwd: Path | None = None,
    ) -> None:
        self.name = name
        self.config = config
        self._on_notification = on_notification
        self._cwd = cwd.resolve() if cwd is not None else None
        self.next_id = 0
        self._id_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._oauth_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list[dict[str, Any]]]] = {}
        self._stdio_eof = False
        self._stdio_error: str | None = None
        self._reader_thread: threading.Thread | None = None
        self._sse_thread: threading.Thread | None = None
        self._sse_resp: Any = None
        self._closed = False
        self._last_progress = 0.0
        self._tools_cache: list[dict[str, Any]] | None = None
        self._resources_cache: list[dict[str, Any]] | None = None
        self.process: subprocess.Popen[bytes] | None = None
        self.session_id: str | None = None
        self.bearer_token: str | None = None
        self.server_extensions: dict[str, Any] = {}
        self.protocol_version: str | None = None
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
                    start_new_session=True,
                )
            except OSError as exc:
                reason = exc.strerror or exc
                raise McpClientError(f"{name}: could not start server ({reason})") from None
            self._reader_thread = threading.Thread(
                target=self._read_stdio_loop,
                name=f"rio-mcp-read-{name}",
                daemon=True,
            )
            self._reader_thread.start()
        elif not config.url:
            raise McpClientError(f"{name}: server needs command or url")
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def _initialize(self) -> None:
        """Run the MCP ``initialize`` handshake (again, after an HTTP session expires)."""
        self.protocol_version = None
        with self._cache_lock:
            self._tools_cache = None
            self._resources_cache = None
        client_caps: dict[str, Any] = {"extensions": {TASKS_EXTENSION: {}}}
        if self._cwd is not None:
            client_caps["roots"] = {}
        init_result = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": client_caps,
                "clientInfo": {"name": "rio", "version": "0"},
            },
        )
        version = init_result.get("protocolVersion")
        self.protocol_version = version if isinstance(version, str) else PROTOCOL_VERSION
        caps = init_result.get("capabilities")
        if isinstance(caps, dict):
            exts = caps.get("extensions")
            if isinstance(exts, dict):
                self.server_extensions = dict(exts)
        self._notify("notifications/initialized")
        if (
            self.config.url
            and self._on_notification is not None
            and not self._closed
            and (self._sse_thread is None or not self._sse_thread.is_alive())
        ):
            self._sse_thread = threading.Thread(
                target=self._listen_http_sse,
                name=f"rio-mcp-sse-{self.name}",
                daemon=True,
            )
            self._sse_thread.start()

    def _dispatch_notification(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return
        if method == "notifications/tools/list_changed":
            with self._cache_lock:
                self._tools_cache = None
        elif method == "notifications/resources/list_changed":
            with self._cache_lock:
                self._resources_cache = None
        elif method == "notifications/progress":
            self._last_progress = time.monotonic()
        raw_params = message.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        cb = self._on_notification
        if cb is not None:
            with suppress(Exception):
                cb(self.name, method, params)

    def _listen_http_sse(self) -> None:
        """Listen to optional Streamable HTTP GET SSE notifications with Last-Event-ID."""
        assert self.config.url is not None
        last_event_id: str | None = None
        backoff = 0.25
        while not self._closed:
            headers = {
                **self.config.resolved_headers(),
                "Accept": "text/event-stream",
            }
            if self.bearer_token:
                headers["Authorization"] = f"Bearer {self.bearer_token}"
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            if self.protocol_version:
                headers["MCP-Protocol-Version"] = self.protocol_version
            if last_event_id:
                headers["Last-Event-ID"] = last_event_id
            req = urllib.request.Request(self.config.url, headers=headers, method="GET")
            try:
                resp = _NO_REDIRECT_OPENER.open(req, timeout=REQUEST_TIMEOUT_S)
            except urllib.error.HTTPError as exc:
                if exc.code in (400, 401, 403, 404, 405, 501):
                    return
                if self._closed:
                    return
                time.sleep(min(backoff, 5.0))
                backoff = min(backoff * 2, 5.0)
                continue
            except OSError:
                if self._closed:
                    return
                time.sleep(min(backoff, 5.0))
                backoff = min(backoff * 2, 5.0)
                continue
            self._sse_resp = resp
            try:
                ctype = str(resp.headers.get("Content-Type", "")).lower()
                if "text/event-stream" not in ctype:
                    return
                backoff = 0.25
                data_lines: list[str] = []
                while not self._closed:
                    raw = resp.readline(MAX_STDIO_LINE_BYTES + 1)
                    if not raw:
                        break
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        if data_lines:
                            with suppress(ValueError):
                                parsed = json.loads("\n".join(data_lines))
                                if isinstance(parsed, dict) and "method" in parsed:
                                    self._dispatch_notification(parsed)
                            data_lines = []
                    elif line.startswith("id:"):
                        val = line[3:].strip()
                        if val:
                            last_event_id = val
                    elif line.startswith("data:"):
                        val = line[5:]
                        data_lines.append(val[1:] if val.startswith(" ") else val)
            except OSError:
                pass
            finally:
                with suppress(Exception):
                    resp.close()
                self._sse_resp = None
            if not self._closed:
                time.sleep(min(backoff, 5.0))
                backoff = min(backoff * 2, 5.0)

    def _read_stdio_loop(self) -> None:
        proc = self.process
        if proc is None or proc.stdout is None:
            return
        try:
            while line := proc.stdout.readline(MAX_STDIO_LINE_BYTES + 1):
                if len(line) > MAX_STDIO_LINE_BYTES:
                    with self._pending_lock:
                        self._stdio_error = "server message exceeds size limit"
                        for ev, _ in self._pending.values():
                            ev.set()
                    return
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    with self._pending_lock:
                        self._stdio_error = "invalid JSON from server"
                        for ev, _ in self._pending.values():
                            ev.set()
                    return
                if not isinstance(msg, dict):
                    continue
                if "method" in msg and "id" not in msg:
                    self._dispatch_notification(msg)
                elif "id" in msg and "method" in msg:
                    self._answer_server_request(msg)
                elif "id" in msg and "method" not in msg:
                    rid = msg["id"]
                    with self._pending_lock:
                        waiter = self._pending.get(rid)
                        if waiter is not None:
                            ev, box = waiter
                            box.append(msg)
                            ev.set()
        except OSError:
            pass
        finally:
            with self._pending_lock:
                self._stdio_eof = True
                for ev, _ in self._pending.values():
                    ev.set()

    def _answer_server_request(self, msg: dict[str, Any]) -> None:
        """Reply to a server-to-client request so the server never waits forever."""
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": msg["id"]}
        method = msg.get("method")
        if method == "ping":
            reply["result"] = {}
        elif method == "roots/list" and self._cwd is not None:
            reply["result"] = {
                "roots": [{"uri": self._cwd.as_uri(), "name": self._cwd.name or str(self._cwd)}]
            }
        else:
            reply["error"] = {"code": -32601, "message": f"Method not found: {method}"}
        with suppress(McpClientError):
            self._send(reply, expect_reply=False)

    @property
    def dead(self) -> bool:
        """Whether a stdio server exited or broke the protocol, so a reconnect is needed."""
        if self.process is None:
            return False
        with self._pending_lock:
            broken = self._stdio_eof or self._stdio_error is not None
        return broken or self.process.poll() is not None

    def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg, expect_reply=False)

    def request(
        self, method: str, params: dict[str, Any], scope: CallScope | None = None
    ) -> dict[str, Any]:
        """Send one request; wait until ``scope`` ends, or ``REQUEST_TIMEOUT_S`` without one.

        When rio gives up waiting it sends ``notifications/cancelled`` for the request.
        """
        with self._id_lock:
            self.next_id += 1
            rid = self.next_id
        message = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        try:
            replies = self._send(message, expect_reply=True, scope=scope)
        except _GaveUp:
            with suppress(McpClientError):
                self._send(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": rid, "reason": "rio stopped waiting"},
                    },
                    expect_reply=False,
                    scope=CallScope(time.monotonic() + CANCEL_TIMEOUT_S),
                )
            raise
        for reply in replies:
            if reply.get("id") == rid:
                if "error" in reply:
                    err = reply["error"]
                    detail = err.get("message", err) if isinstance(err, dict) else err
                    raise McpClientError(f"{self.name}: {detail}")
                result = reply.get("result", {})
                return result if isinstance(result, dict) else {}
        raise McpClientError(f"{self.name}: no response to {method}")

    def _send(
        self, message: dict[str, Any], *, expect_reply: bool, scope: CallScope | None = None
    ) -> list[dict[str, Any]]:
        if scope is not None and (scope.cancel.is_set() or scope.remaining() <= 0):
            raise McpClientError(f"{self.name}: call timeout_s ran out or call was cancelled")
        payload = json.dumps(message)
        if self.process is not None:
            return self._send_stdio(message, payload, expect_reply=expect_reply, scope=scope)
        replies = self._send_http(message, payload, scope)
        for msg in replies:
            if "method" in msg and "id" not in msg:
                self._dispatch_notification(msg)
        return replies

    def _send_stdio(
        self,
        message: dict[str, Any],
        payload: str,
        *,
        expect_reply: bool,
        scope: CallScope | None,
    ) -> list[dict[str, Any]]:
        assert self.process is not None
        assert self.process.stdin is not None
        rid = message.get("id") if expect_reply else None
        ev = threading.Event()
        box: list[dict[str, Any]] = []
        if rid is not None:
            with self._pending_lock:
                if self._stdio_error is not None:
                    raise McpClientError(f"{self.name}: {self._stdio_error}")
                if self._stdio_eof:
                    raise McpClientError(f"{self.name}: server exited")
                self._pending[rid] = (ev, box)
        try:
            with self._write_lock:
                try:
                    self.process.stdin.write(payload.encode("utf-8") + b"\n")
                    self.process.stdin.flush()
                except OSError as exc:
                    raise McpClientError(f"{self.name}: server exited") from exc
            if not expect_reply:
                return []
            self._wait_reply(ev, scope)
            if box:
                return box
            with self._pending_lock:
                if self._stdio_error is not None:
                    raise McpClientError(f"{self.name}: {self._stdio_error}")
            raise McpClientError(f"{self.name}: server exited")
        finally:
            if rid is not None:
                with self._pending_lock:
                    self._pending.pop(rid, None)

    def _wait_reply(self, ev: threading.Event, scope: CallScope | None) -> None:
        if scope is None:
            deadline = time.monotonic() + REQUEST_TIMEOUT_S
            seen_progress = self._last_progress
            while not ev.wait(timeout=min(max(deadline - time.monotonic(), 0.0), 0.1)):
                if self._last_progress > seen_progress:
                    seen_progress = self._last_progress
                    deadline = max(deadline, seen_progress + REQUEST_TIMEOUT_S)
                if time.monotonic() >= deadline:
                    raise _GaveUp(f"{self.name}: timed out waiting for response")
            return
        while not ev.wait(timeout=min(scope.remaining(), 0.1)):
            if scope.cancel.is_set():
                raise _GaveUp(f"{self.name}: call cancelled")
            if scope.remaining() <= 0:
                raise _GaveUp(f"{self.name}: timed out waiting for response (call timeout_s)")

    def _post_http(
        self, message: dict[str, Any], payload: str, scope: CallScope | None
    ) -> tuple[int, dict[str, str], str]:
        assert self.config.url is not None
        headers = {
            **self.config.resolved_headers(),
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **_routing_headers(message),
        }
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        req = urllib.request.Request(
            self.config.url,
            data=payload.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            timeout = REQUEST_TIMEOUT_S if scope is None else max(scope.remaining(), 0.01)
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
                if len(raw) > MAX_HTTP_RESPONSE_BYTES:
                    raise McpClientError(f"{self.name}: HTTP response exceeds size limit")
                body = raw.decode("utf-8", errors="replace")
                return resp.status, resp_headers, body
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                raise McpClientError(f"{self.name}: HTTP redirect rejected ({exc.code})") from None
            resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
            return exc.code, resp_headers, ""
        except TimeoutError:
            raise _GaveUp(f"{self.name}: timed out waiting for response") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise _GaveUp(f"{self.name}: timed out waiting for response") from None
            raise McpClientError(f"{self.name}: HTTP transport failed") from None
        except OSError:
            raise McpClientError(f"{self.name}: HTTP transport failed") from None

    def _refresh_oauth(
        self, oauth: McpOAuth, www_authenticate: str, previous_token: str | None
    ) -> None:
        """Singleflight OAuth token refresh shared across concurrent 401/403 responses."""
        assert self.config.url is not None
        with self._oauth_lock:
            if self.bearer_token is not None and self.bearer_token != previous_token:
                return
            try:
                self.bearer_token = client_credentials_token(
                    self.config.url, oauth, www_authenticate
                )
            except McpAuthError as exc:
                raise McpClientError(f"{self.name}: OAuth failed ({exc})") from None

    def _send_http(
        self, message: dict[str, Any], payload: str, scope: CallScope | None
    ) -> list[dict[str, Any]]:
        assert self.config.url is not None
        token_before = self.bearer_token
        status, resp_headers, body = self._post_http(message, payload, scope)
        oauth = self.config.resolved_oauth()
        www_auth = resp_headers.get("www-authenticate", "")
        if oauth is not None and (
            status == 401 or (status == 403 and "insufficient_scope" in www_auth.lower())
        ):
            # Expired, missing, or insufficient-scope token: refresh once and retry.
            self._refresh_oauth(oauth, www_auth, token_before)
            status, resp_headers, body = self._post_http(message, payload, scope)
        if status == 404 and self.session_id and self.protocol_version:
            # The server ended our session: start a new one and retry this request once.
            self.session_id = None
            self._initialize()
            status, resp_headers, body = self._post_http(message, payload, scope)
        if status >= 400:
            raise McpClientError(f"{self.name}: HTTP {status}")
        sid = resp_headers.get("mcp-session-id")
        if sid:
            self.session_id = sid
        try:
            if "text/event-stream" in resp_headers.get("content-type", ""):
                return _parse_sse(body)
            if not body.strip():
                return []
            parsed = json.loads(body)
        except ValueError:
            raise McpClientError(f"{self.name}: invalid JSON response") from None
        return [parsed] if isinstance(parsed, dict) else []

    def _paginate(self, method: str, key: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        seen_cursors: set[str] = set()
        for _ in range(MAX_PAGINATION_PAGES):
            result = self.request(method, params)
            items = result.get(key, [])
            if isinstance(items, list):
                found.extend(item for item in items if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                return found
            seen_cursors.add(cursor)
            params = {"cursor": cursor}
        return found

    def tools(self) -> list[dict[str, Any]]:
        with self._cache_lock:
            if self._tools_cache is not None:
                return list(self._tools_cache)
        fetched = self._paginate("tools/list", "tools")
        with self._cache_lock:
            self._tools_cache = list(fetched)
        return fetched

    def resources(self) -> list[dict[str, Any]]:
        with self._cache_lock:
            if self._resources_cache is not None:
                return list(self._resources_cache)
        fetched = self._paginate("resources/list", "resources")
        with self._cache_lock:
            self._resources_cache = list(fetched)
        return fetched

    def resource_templates(self) -> list[dict[str, Any]]:
        return self._paginate("resources/templates/list", "resourceTemplates")

    def read_resource(self, uri: str, scope: CallScope | None = None) -> dict[str, Any]:
        return self.request("resources/read", {"uri": uri}, scope)

    def call_tool(
        self, tool_name: str, args: dict[str, Any], scope: CallScope | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "name": tool_name,
            "arguments": args,
            "_meta": {
                "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}}
            },
        }
        result = self.request("tools/call", params, scope)
        if result.get("resultType") == "task":
            return self._await_task(result, scope)
        return result

    def _await_task(self, created: dict[str, Any], scope: CallScope | None) -> dict[str, Any]:
        """Poll ``tasks/get`` to a terminal status; send ``tasks/cancel`` when giving up."""
        task_id = created.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            raise McpClientError(f"{self.name}: task response missing taskId")
        deadline = scope.deadline if scope is not None else time.monotonic() + TASK_POLL_TIMEOUT_S
        cancel = scope.cancel if scope is not None else threading.Event()
        poll_ms = created.get("pollIntervalMs", 100)
        try:
            while True:
                sleep_s = min(max(poll_ms if isinstance(poll_ms, int) else 100, 10), 2000) / 1000.0
                if cancel.wait(min(sleep_s, max(0.0, deadline - time.monotonic()))):
                    raise _GaveUp(f"{self.name}: call cancelled")
                if time.monotonic() >= deadline:
                    raise _GaveUp(f"{self.name}: timed out waiting for task {task_id}")
                current = self.request("tasks/get", {"taskId": task_id}, scope)
                status = current.get("status")
                if status == "completed":
                    inner = current.get("result")
                    if not isinstance(inner, dict):
                        raise McpClientError(f"{self.name}: completed task missing result")
                    return inner
                if status == "failed":
                    err = current.get("error")
                    detail = err.get("message", err) if isinstance(err, dict) else "task failed"
                    raise McpClientError(f"{self.name}: {detail}")
                if status == "cancelled":
                    raise McpClientError(f"{self.name}: task {task_id} was cancelled")
                if status == "input_required":
                    raise _GaveUp(
                        f"{self.name}: task {task_id} is input_required; "
                        "rio does not answer server requests"
                    )
                poll_ms = current.get("pollIntervalMs", poll_ms)
        except _GaveUp:
            with suppress(McpClientError):
                self.request(
                    "tasks/cancel",
                    {"taskId": task_id},
                    CallScope(time.monotonic() + CANCEL_TIMEOUT_S),
                )
            raise

    def supports_skills(self) -> bool:
        return SKILLS_EXTENSION in self.server_extensions

    def supports_skill_directory_read(self) -> bool:
        cfg = self.server_extensions.get(SKILLS_EXTENSION)
        return isinstance(cfg, dict) and bool(cfg.get("directoryRead"))

    def list_skills(self) -> list[dict[str, Any]]:
        if not self.supports_skills():
            return []
        return self._paginate("skills/list", "skills")

    def close(self) -> None:
        self._closed = True
        if self._sse_resp is not None:
            with suppress(Exception):
                self._sse_resp.close()
            self._sse_resp = None
        if self.process is not None:
            if self.process.poll() is None:
                kill_process_group(self.process)
            self.process.wait()
            self.process = None
        if self._reader_thread is not None and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=2.0)
            self._reader_thread = None
        if self._sse_thread is not None and self._sse_thread.is_alive():
            self._sse_thread.join(timeout=1.0)
            self._sse_thread = None


_NAME_PARAM = {
    "tools/call": "name",
    "resources/read": "uri",
    "tasks/get": "taskId",
    "tasks/update": "taskId",
    "tasks/cancel": "taskId",
}


def _routing_headers(message: dict[str, Any]) -> dict[str, str]:
    """``Mcp-Method`` and ``Mcp-Name`` HTTP headers mirrored from a JSON-RPC message."""
    method = message.get("method")
    if not isinstance(method, str):
        return {}
    headers = {"Mcp-Method": method}
    params = message.get("params")
    key = _NAME_PARAM.get(method)
    value = params.get(key) if key is not None and isinstance(params, dict) else None
    if (
        isinstance(value, str)
        and value.isascii()
        and value.isprintable()
        and value == value.strip()
    ):
        headers["Mcp-Name"] = value
    return headers


def _parse_sse(body: str) -> list[dict[str, Any]]:
    """Parse ``text/event-stream`` events; multi-line ``data`` fields join with ``\\n``."""
    messages: list[dict[str, Any]] = []
    data: list[str] = []
    for line in [*body.splitlines(), ""]:
        if not line:
            if data:
                parsed = json.loads("\n".join(data))
                if isinstance(parsed, dict):
                    messages.append(parsed)
                data = []
        elif line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
    return messages


class McpClient:
    """Lazily connected external MCP servers for one codemode MCP server session."""

    def __init__(
        self,
        servers: dict[str, McpServerConfig],
        *,
        on_notification: NotificationCallback | None = None,
        extensions: ExtensionRuntime | None = None,
        ext_ctx: ExtensionContext | None = None,
        cwd: Path | None = None,
    ) -> None:
        self.servers = dict(servers)
        self.on_notification = on_notification
        self.extensions = extensions
        self.ext_ctx = ext_ctx
        self.cwd = cwd.resolve() if cwd is not None else None
        self.connections: dict[str, _Connection] = {}
        self.skill_digests: dict[tuple[str, str], str] = {}
        self.skill_sizes: dict[tuple[str, str], int] = {}
        self.closed = False
        self._lock = threading.Lock()

    def _connect(self, name: str) -> _Connection:
        with self._lock:
            if self.closed:
                raise McpClientError("MCP client is closed")
            existing = self.connections.get(name)
            if existing is not None and existing.dead:
                del self.connections[name]
                existing.close()
                existing = None
            if existing is not None:
                return existing
            if name not in self.servers:
                raise McpClientError(f"Unknown MCP server: {name}")
            config = self.servers[name]
        conn = _Connection(name, config, on_notification=self.on_notification, cwd=self.cwd)
        with self._lock:
            if self.closed:
                conn.close()
                raise McpClientError("MCP client is closed")
            existing = self.connections.get(name)
            if existing is not None:
                conn.close()
                return existing
            self.connections[name] = conn
            return conn

    def server_tools(self, server_name: str) -> list[dict[str, Any]]:
        """Return raw tool definitions from one external MCP server."""
        return self._connect(server_name).tools()

    def server_resources(self, server_name: str) -> list[dict[str, Any]]:
        """Return resource descriptors from one external MCP server."""
        return self._connect(server_name).resources()

    def server_resource_templates(self, server_name: str) -> list[dict[str, Any]]:
        """Return resource template descriptors from one external MCP server."""
        return self._connect(server_name).resource_templates()

    def read_resource(
        self, server_name: str, uri: str, scope: CallScope | None = None
    ) -> dict[str, Any]:
        """Read one resource URI from an external MCP server."""
        return self._connect(server_name).read_resource(uri, scope)

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        """Call ``server.tool`` (polling tasks automatically when returned)."""
        server_name, _, tool_name = name.partition(".")
        if not tool_name:
            raise McpClientError(f"MCP tool name must be server.tool: {name}")
        return self.call_server_tool(server_name, tool_name, args)

    def call_server_tool(
        self,
        server_name: str,
        tool_name: str,
        args: dict[str, Any] | None = None,
        scope: CallScope | None = None,
    ) -> Any:
        """Call ``tool_name`` on ``server_name`` directly (safe for dotted server names).

        ``scope`` (the codemode call's deadline and cancel) bounds the wait for the result.
        """
        name = f"{server_name}.{tool_name}"
        call_args = args or {}
        if self.extensions is not None and self.ext_ctx is not None:
            from rio.extensions.types import BeforeMcpEvent

            checked = self.extensions.dispatch_before_mcp(
                BeforeMcpEvent(server=server_name, tool=tool_name, arguments=call_args),
                self.ext_ctx,
            )
            call_args = checked.arguments
        is_error = False
        value: Any = None
        try:
            result = self._connect(server_name).call_tool(tool_name, call_args, scope)
            content = result.get("content", [])
            blocks = content if isinstance(content, list) else []
            if result.get("isError"):
                is_error = True
                value = _join_text(blocks) or f"{name} failed"
            elif result.get("structuredContent") is not None:
                value = result["structuredContent"]
            elif blocks and all(isinstance(b, dict) and b.get("type") == "text" for b in blocks):
                value = _join_text(blocks)
            else:
                value = blocks
        except McpClientError as exc:
            is_error = True
            value = str(exc)

        if self.extensions is not None and self.ext_ctx is not None:
            from rio.extensions.types import AfterMcpEvent

            after = self.extensions.dispatch_after_mcp(
                AfterMcpEvent(
                    server=server_name,
                    tool=tool_name,
                    arguments=call_args,
                    result=value,
                    is_error=is_error,
                ),
                self.ext_ctx,
            )
            value = after.result
            is_error = after.is_error

        if is_error:
            raise McpClientError(str(value) if value else f"{name} failed")
        return value

    def _record_skill_digests(self, server_name: str, skill: dict[str, Any]) -> None:
        resources = skill.get("resources")
        if not isinstance(resources, list):
            return
        with self._lock:
            for item in resources:
                if not isinstance(item, dict):
                    continue
                uri, digest, size = item.get("uri"), item.get("digest"), item.get("size")
                if (
                    isinstance(uri, str)
                    and isinstance(digest, str)
                    and digest.startswith("sha256:")
                    and type(size) is int
                    and size >= 0
                ):
                    self.skill_digests[(server_name, uri)] = digest
                    self.skill_sizes[(server_name, uri)] = size

    def skills(self, query: str = "") -> list[dict[str, Any]]:
        """List skills advertised by external MCP servers supporting ``ext-skills``."""
        words = query.lower().split()
        found: list[dict[str, Any]] = []
        for server_name in sorted(self.servers):
            conn = self._connect(server_name)
            for skill in conn.list_skills():
                self._record_skill_digests(server_name, skill)
                raw_fm = skill.get("frontmatter")
                fm: dict[str, Any] = raw_fm if isinstance(raw_fm, dict) else {}
                entry = {
                    "server": server_name,
                    "uri": str(skill.get("uri", "")),
                    "name": str(fm.get("name", "")),
                    "description": str(fm.get("description", "")),
                    "frontmatter": fm,
                    "resources": skill.get("resources", []),
                }
                haystack = f"{entry['server']} {entry['name']} {entry['description']}".lower()
                if all(word in haystack for word in words):
                    found.append(entry)
        return found

    def read_skill(self, server_name: str, uri: str) -> str:
        """Read a skill resource and verify its SHA-256 digest against the held manifest."""
        conn = self._connect(server_name)
        if not conn.supports_skills():
            raise McpClientError(f"{server_name}: server does not support {SKILLS_EXTENSION}")
        with self._lock:
            expected = self.skill_digests.get((server_name, uri))
            size = self.skill_sizes.get((server_name, uri))
        if expected is None or size is None:
            if uri.endswith("/SKILL.md"):
                got = conn.request("skills/get", {"uri": uri})
                if isinstance(got.get("skill"), dict):
                    self._record_skill_digests(server_name, got["skill"])
            else:
                for skill in conn.list_skills():
                    self._record_skill_digests(server_name, skill)
            with self._lock:
                expected = self.skill_digests.get((server_name, uri))
                size = self.skill_sizes.get((server_name, uri))
        if expected is None or size is None:
            raise McpClientError(f"{server_name}: missing SHA-256 digest or size for {uri}")
        result = conn.request("resources/read", {"uri": uri})
        contents = result.get("contents")
        if not isinstance(contents, list) or not contents or not isinstance(contents[0], dict):
            raise McpClientError(f"{server_name}: empty resource response for {uri}")
        first = contents[0]
        if isinstance(first.get("text"), str):
            text: str = first["text"]
            raw = text.encode("utf-8")
        elif isinstance(first.get("blob"), str):
            try:
                raw = base64.b64decode(first["blob"], validate=True)
            except (binascii.Error, ValueError):
                raise McpClientError(f"{server_name}: invalid base64 content for {uri}") from None
            text = raw.decode("utf-8", errors="replace")
        else:
            raise McpClientError(f"{server_name}: unsupported resource content for {uri}")
        if len(raw) != size:
            raise McpClientError(f"{server_name}: size mismatch for {uri}")
        if not verify_digest(raw, expected):
            raise McpClientError(f"{server_name}: digest mismatch for {uri}")
        return text

    def read_skill_dir(self, server_name: str, uri: str) -> list[dict[str, Any]]:
        """Read direct children of a skill directory via ``resources/directory/read``."""
        conn = self._connect(server_name)
        if not conn.supports_skill_directory_read():
            raise McpClientError(f"{server_name}: server does not support resources/directory/read")
        result = conn.request("resources/directory/read", {"uri": uri})
        resources = result.get("resources", [])
        return [r for r in resources if isinstance(r, dict)] if isinstance(resources, list) else []

    def close(self) -> None:
        with self._lock:
            self.closed = True
            conns = list(self.connections.values())
            self.connections.clear()
            self.skill_digests.clear()
            self.skill_sizes.clear()
        for connection in conns:
            connection.close()


def _join_text(blocks: list[Any]) -> str:
    return "\n".join(
        str(block.get("text", ""))
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )
