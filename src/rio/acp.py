"""Agent Client Protocol (ACP v1) server over stdio JSON-RPC 2.0.

Editors such as Zed and JetBrains start ``rio acp`` as a local subprocess and
exchange newline-delimited JSON-RPC on stdin/stdout. Each prompt runs the
selected agent CLI headless with Rio's Small Python codemode MCP server and
streams output back through ``session/update`` notifications.

Client-supplied per-session ``mcpServers`` never touch disk: they are held in
memory and served to ``rio mcp`` over a private ``0600`` Unix domain socket
authenticated with a per-session ``RIO_MCP_SOCKET_TOKEN`` (which ``rio.shellenv``
strips from ``/rio/cmd/`` subprocesses).
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import queue
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from rio.agents import (
    AGENT_SPECS,
    AGENTS,
    THINKING_LABELS,
    Launch,
    Run,
    fallback_path,
    load_agent_models,
    resolve_executable,
    resolve_launch,
)
from rio.extensions.runtime import ExtensionRuntime, discover_extension_paths
from rio.extensions.types import (
    BeforeRunEvent,
    ExtensionBlockedError,
    ExtensionContext,
    RunEndEvent,
    RunStartEvent,
)
from rio.inbox import EventKind, EventPriority, EventSource, append_event
from rio.mcp_client import (
    McpServerConfig,
    load_servers,
    valid_http_header,
    valid_http_url,
    valid_server_name,
)
from rio.snapshots import SnapshotError, SnapshotStore, load_snapshots_enabled
from rio.version import current_version

PROTOCOL_VERSION = 1
MAX_BYTES = 16 * 1024 * 1024
MAX_BROKER_REQUEST_BYTES = 256 * 1024
MAX_SESSIONS = 64
MAX_MCP_SERVERS = 64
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


class RpcError(Exception):
    """Protocol-level JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class PromptResult(BaseModel):
    """Outcome of running one agent CLI invocation for an ACP prompt."""

    returncode: int
    cancelled: bool = False
    error: str | None = None


class SessionConfig(BaseModel):
    """Configuration for one ACP session (updated safely via ``session/set_config_option``)."""

    session_id: str
    cwd: Path
    home: Path
    agent: str
    model: str | None = None
    thinking: str | None = None
    mcp_socket: Path | None = None
    mcp_socket_token: str | None = None
    mcp_names: list[str] = Field(default_factory=list)
    extension_paths: list[Path] = Field(default_factory=list)
    extension_flags: dict[str, bool | str] = Field(default_factory=dict)
    direct_tools: list[str] = Field(default_factory=list)


def _valid_model_id(value: str) -> bool:
    return (
        bool(value)
        and len(value) <= 128
        and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


def _require_string(obj: dict[str, Any], key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value or "\x00" in value:
        raise RpcError(-32602, f"{key} must be a nonempty string.")
    return value


def parse_prompt(blocks: Any) -> str:
    """Extract prompt text from ACP content blocks."""
    if not isinstance(blocks, list) or not blocks:
        raise RpcError(-32602, "prompt must be a nonempty list of content blocks.")
    parts: list[str] = []
    for block in blocks:
        if not isinstance(block, dict):
            raise RpcError(-32602, "Content blocks must be objects.")
        kind = block.get("type")
        if kind == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise RpcError(-32602, "Text content must be a string.")
            parts.append(text)
        elif kind == "resource_link":
            parts.append(f"{_require_string(block, 'name')}: {_require_string(block, 'uri')}")
        elif kind == "resource":
            resource = block.get("resource")
            if not isinstance(resource, dict):
                raise RpcError(-32602, "resource must be an object.")
            uri = _require_string(resource, "uri")
            text = resource.get("text")
            if not isinstance(text, str):
                raise RpcError(-32602, "Only text resources are supported.")
            parts.append(f"{uri}:\n{text}")
        else:
            raise RpcError(-32602, "Unsupported prompt content type.")
    joined = "\n\n".join(parts)
    if not joined.strip():
        raise RpcError(-32602, "The prompt must not be empty.")
    return joined


def _parse_pairs(raw: Any, field: str, *, http_headers: bool = False) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise RpcError(-32602, f"{field} must be a list of name/value objects.")
    pairs: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise RpcError(-32602, f"{field} entries must be objects.")
        name = _require_string(item, "name")
        if name in pairs:
            raise RpcError(-32602, f"Duplicate {field} entry: {name!r}.")
        value = item.get("value")
        if not isinstance(value, str) or "\x00" in value:
            raise RpcError(-32602, f"{field} values must be strings.")
        if http_headers and not valid_http_header(name, value):
            raise RpcError(-32602, f"Invalid HTTP header: {name!r}.")
        pairs[name] = value
    return pairs


def parse_mcp_servers(raw: Any) -> dict[str, McpServerConfig]:
    """Validate client-supplied ACP ``mcpServers`` entries (stdio and Streamable HTTP)."""
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise RpcError(-32602, "mcpServers must be a list.")
    if len(raw) > MAX_MCP_SERVERS:
        raise RpcError(-32602, f"At most {MAX_MCP_SERVERS} MCP servers per session.")
    parsed: dict[str, McpServerConfig] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            raise RpcError(-32602, "MCP server entries must be objects.")
        name = _require_string(entry, "name")
        if not valid_server_name(name):
            raise RpcError(-32602, f"Invalid MCP server name: {name!r}.")
        if name in parsed:
            raise RpcError(-32602, f"Duplicate MCP server name: {name!r}.")
        transport = entry.get("type", "stdio")
        if transport == "http":
            url = _require_string(entry, "url")
            if not valid_http_url(url):
                raise RpcError(
                    -32602,
                    "HTTP MCP server url must be http:// or https:// without userinfo/fragments.",
                )
            headers = _parse_pairs(entry.get("headers"), "headers", http_headers=True)
            parsed[name] = McpServerConfig(url=url, headers=headers, literal=True)
        elif transport == "stdio" or "command" in entry:
            command = _require_string(entry, "command")
            raw_args = entry.get("args", [])
            if not isinstance(raw_args, list) or not all(
                isinstance(a, str) and "\x00" not in a for a in raw_args
            ):
                raise RpcError(-32602, "stdio MCP server args must be a list of strings.")
            env = _parse_pairs(entry.get("env"), "env", http_headers=False)
            parsed[name] = McpServerConfig(command=command, args=raw_args, env=env, literal=True)
        else:
            raise RpcError(-32602, f"Unsupported MCP transport: {transport!r}.")
    return parsed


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


class _ProcessHandle:
    """Thread-safe wrapper around one running agent subprocess for cancellation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._cancelled = False

    def attach(self, proc: subprocess.Popen[str]) -> bool:
        with self._lock:
            self._proc = proc
            if self._cancelled:
                _kill_group(proc)
                return False
            return True

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._proc is not None and self._proc.poll() is None:
                _kill_group(self._proc)

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


def _run_launch(
    spec: Launch,
    cwd: Path,
    on_chunk: Callable[[str], None],
    handle: _ProcessHandle,
) -> PromptResult:
    """Write launch files, stream stdout from the agent CLI, and always restore files."""
    saved = {path: path.read_bytes() if path.exists() else None for path in spec.files}
    try:
        for path, text in spec.files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        argv, env = resolve_launch(spec)
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
            )
        except FileNotFoundError:
            return PromptResult(
                returncode=1,
                cancelled=handle.cancelled,
                error=f"{spec.argv[0]} is not installed or not on PATH.",
            )
        except OSError:
            return PromptResult(returncode=1, cancelled=handle.cancelled)
        if not handle.attach(proc):
            proc.wait()
            return PromptResult(returncode=-signal.SIGKILL, cancelled=True)
        assert proc.stdout is not None
        for line in proc.stdout:
            if line:
                on_chunk(line)
        code = proc.wait()
        return PromptResult(returncode=code, cancelled=handle.cancelled)
    finally:
        for path, old in saved.items():
            if old is None:
                path.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    path.parent.rmdir()
            else:
                path.write_bytes(old)


Runner = Callable[[Run, Launch, Callable[[str], None], _ProcessHandle], PromptResult]


def _default_runner(
    run: Run,
    spec: Launch,
    on_chunk: Callable[[str], None],
    handle: _ProcessHandle,
) -> PromptResult:
    return _run_launch(spec, run.cwd, on_chunk, handle)


class _Session:
    """Runtime state for one active ACP session."""

    def __init__(
        self,
        config: SessionConfig,
        write: Callable[[dict[str, Any]], None],
        runner: Runner,
        broker: _McpSocketBroker | None = None,
        *,
        snapshots_root: Path | None = None,
        snapshots_enabled: bool = False,
        extensions: ExtensionRuntime | None = None,
        custom_models: dict[str, list[str]] | None = None,
    ) -> None:
        self.config = config
        self.write = write
        self.runner = runner
        self.broker = broker
        self.snapshots_root = snapshots_root
        self.snapshots_enabled = snapshots_enabled
        self.extensions = extensions
        self.custom_models = custom_models or {}
        self.lock = threading.RLock()
        self.active = False
        self.handle: _ProcessHandle | None = None
        self.thread: threading.Thread | None = None

    def _models_for(self, agent: str) -> list[str]:
        if agent in self.custom_models:
            return list(self.custom_models[agent])
        return list(AGENT_SPECS[agent].models)

    def mode_state(self) -> dict[str, Any]:
        """Build ACP ``SessionModeState`` listing available agent CLIs."""
        search_path = fallback_path(os.environ.get("PATH"))
        with self.lock:
            current_agent = self.config.agent
        modes: list[dict[str, Any]] = []
        for name, spec in AGENT_SPECS.items():
            installed = resolve_executable(name, path=search_path) is not None
            desc = spec.description if installed else f"{spec.description} (not found on PATH)"
            modes.append({"id": name, "name": spec.label, "description": desc})
        return {"currentModeId": current_agent, "availableModes": modes}

    def config_options(self) -> list[dict[str, Any]]:
        """Build ACP v1 ``configOptions`` for agent, model, thinking, snapshots, and extensions."""
        search_path = fallback_path(os.environ.get("PATH"))
        with self.lock:
            agent = self.config.agent
            model = self.config.model
            thinking = self.config.thinking
            snapshots = self.snapshots_enabled
            ext_flags = dict(self.config.extension_flags)

        agent_opts: list[dict[str, Any]] = []
        for name, spec in AGENT_SPECS.items():
            installed = resolve_executable(name, path=search_path) is not None
            desc = spec.description if installed else f"{spec.description} (not found on PATH)"
            agent_opts.append({"value": name, "name": spec.label, "description": desc})

        model_ids = self._models_for(agent)
        if model and model not in model_ids:
            model_ids = [model, *model_ids]
        model_opts: list[dict[str, Any]] = [
            {
                "value": "default",
                "name": "Default",
                "description": f"Use {AGENT_SPECS[agent].label}'s default model.",
            },
            *({"value": m, "name": m} for m in model_ids),
        ]

        options: list[dict[str, Any]] = [
            {
                "type": "select",
                "id": "agent",
                "name": "Agent",
                "description": "Headless agent CLI backend driving the bare LLM loop.",
                "category": "mode",
                "currentValue": agent,
                "options": agent_opts,
            },
            {
                "type": "select",
                "id": "model",
                "name": "Model",
                "description": f"Model passed to {AGENT_SPECS[agent].label}.",
                "category": "model",
                "currentValue": model or "default",
                "options": model_opts,
            },
        ]

        levels = AGENT_SPECS[agent].thinking_levels
        if levels:
            thinking_opts: list[dict[str, Any]] = [
                {
                    "value": "default",
                    "name": "Default",
                    "description": "Use the agent CLI's default reasoning effort.",
                },
                *({"value": lvl, "name": THINKING_LABELS.get(lvl, lvl.title())} for lvl in levels),
            ]
            options.append(
                {
                    "type": "select",
                    "id": "thought_level",
                    "name": "Thinking",
                    "description": "Reasoning effort passed to the agent CLI.",
                    "category": "thought_level",
                    "currentValue": thinking if thinking in levels else "default",
                    "options": thinking_opts,
                }
            )

        options.append(
            {
                "type": "boolean",
                "id": "snapshots",
                "name": "Workspace Snapshots",
                "description": "Capture a git-safe workspace snapshot before each turn.",
                "category": "model_config",
                "currentValue": snapshots,
            }
        )

        if self.extensions is not None:
            for flag in self.extensions.flags():
                if flag.flag_type == "bool":
                    options.append(
                        {
                            "type": "boolean",
                            "id": f"ext:{flag.name}",
                            "name": flag.name,
                            "description": flag.description
                            or f"Extension flag ({flag.extension}).",
                            "currentValue": bool(ext_flags.get(flag.name, flag.default)),
                        }
                    )
        return options

    def set_config_option(
        self, config_id: str, value: Any, *, notify: bool = True
    ) -> list[dict[str, Any]]:
        """Update one session config option and optionally emit ACP update notifications."""
        agent_changed = False
        with self.lock:
            if config_id == "agent":
                if not isinstance(value, str) or value not in AGENTS:
                    raise RpcError(-32602, f"Unsupported agent: {value!r}.")
                if value != self.config.agent:
                    self.config.agent = value
                    agent_changed = True
                    if self.config.model and self.config.model not in self._models_for(value):
                        self.config.model = None
                    if (
                        self.config.thinking
                        and self.config.thinking not in AGENT_SPECS[value].thinking_levels
                    ):
                        self.config.thinking = None
            elif config_id == "model":
                if not isinstance(value, str) or not _valid_model_id(value):
                    raise RpcError(-32602, "model must be a valid non-whitespace model identifier.")
                self.config.model = None if value == "default" else value
            elif config_id == "thought_level":
                levels = AGENT_SPECS[self.config.agent].thinking_levels
                if not levels:
                    raise RpcError(
                        -32602,
                        f"{AGENT_SPECS[self.config.agent].label} does not support thought_level.",
                    )
                if not isinstance(value, str) or (value != "default" and value not in levels):
                    raise RpcError(
                        -32602,
                        f"thought_level must be 'default' or one of {levels}.",
                    )
                self.config.thinking = None if value == "default" else value
            elif config_id == "snapshots":
                if not isinstance(value, bool):
                    raise RpcError(-32602, "snapshots must be a boolean.")
                self.snapshots_enabled = value
            elif config_id.startswith("ext:") and self.extensions is not None:
                flag_name = config_id[4:]
                known = {f.name: f for f in self.extensions.flags()}
                flag_def = known.get(flag_name)
                if flag_def is None or flag_def.flag_type != "bool":
                    raise RpcError(-32602, f"Unknown configId: {config_id!r}.")
                if not isinstance(value, bool):
                    raise RpcError(-32602, f"{config_id} must be a boolean.")
                self.config.extension_flags[flag_name] = value
                self.extensions.set_flag_values({flag_name: value})
            else:
                raise RpcError(-32602, f"Unknown configId: {config_id!r}.")
            new_agent = self.config.agent

        updated = self.config_options()
        if notify:
            if agent_changed:
                self.update(sessionUpdate="current_mode_update", currentModeId=new_agent)
            self.update(sessionUpdate="config_option_update", configOptions=updated)
        return updated

    def set_mode(self, mode_id: str) -> None:
        self.set_config_option("agent", mode_id, notify=True)

    def update(self, **payload: Any) -> None:
        self.write(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": self.config.session_id, "update": payload},
            }
        )

    def emit_tool_event(self, event: dict[str, Any]) -> None:
        """Forward a validated ``tool_call`` / ``tool_call_update`` while a prompt is active."""
        with self.lock:
            if not self.active:
                return
            self.update(**event)

    def prompt(self, rid: Any, text: str, finish: Callable[[Any, dict[str, Any]], None]) -> None:
        with self.lock:
            if self.active:
                raise RpcError(-32000, "A prompt is already running in this session.")
            self.active = True
            handle = _ProcessHandle()
            self.handle = handle

        def _worker() -> None:
            def _chunk(chunk: str) -> None:
                self.update(
                    sessionUpdate="agent_message_chunk",
                    content={"type": "text", "text": chunk},
                )

            with self.lock:
                turn_agent = self.config.agent
                turn_model = self.config.model
                turn_thinking = self.config.thinking
                turn_snapshots = self.snapshots_enabled
                turn_ext_flags = dict(self.config.extension_flags)

            snap_store: SnapshotStore | None = None
            snap_id: str | None = None
            if turn_snapshots:
                with contextlib.suppress(SnapshotError):
                    snap_store = SnapshotStore(self.config.cwd, root=self.snapshots_root)
                    snap_id = snap_store.create(label=f"acp:{self.config.session_id}").snapshot_id

            ext_ctx = (
                ExtensionContext(
                    cwd=self.config.cwd,
                    run_dir=self.config.home,
                    run_id=self.config.session_id,
                    mode="acp",
                    runtime=self.extensions,
                    snapshots_root=self.snapshots_root,
                )
                if self.extensions is not None
                else None
            )

            try:
                current_task = text
                iteration = 0
                reply: dict[str, Any] = {"result": {"stopReason": "end_turn"}}
                while True:
                    run = Run(
                        task=current_task,
                        cwd=self.config.cwd,
                        home=self.config.home,
                        model=turn_model,
                        thinking=turn_thinking,
                        mcp_socket=self.config.mcp_socket,
                        mcp_socket_token=self.config.mcp_socket_token,
                        mcp_servers=self.config.mcp_names,
                        extensions=self.config.extension_paths,
                        extension_flags=turn_ext_flags,
                        direct_tools=self.config.direct_tools,
                    )
                    if self.extensions is not None and ext_ctx is not None:
                        try:
                            checked = self.extensions.dispatch_before_run(
                                BeforeRunEvent(
                                    task=run.task,
                                    agent=turn_agent,
                                    model=run.model,
                                    cwd=run.cwd,
                                    system_prompt=run.system,
                                    env={},
                                    iteration=iteration,
                                ),
                                ext_ctx,
                            )
                        except ExtensionBlockedError as exc:
                            reply = {"error": {"code": -32603, "message": str(exc)}}
                            break
                        run = run.model_copy(
                            update={
                                "task": checked.task,
                                "system_override": checked.system_prompt,
                                "extra_env": checked.env,
                            }
                        )
                        self.extensions.dispatch_run_start(
                            RunStartEvent(
                                task=run.task,
                                agent=turn_agent,
                                model=run.model,
                                cwd=run.cwd,
                                run_id=self.config.session_id,
                                iteration=iteration,
                            ),
                            ext_ctx,
                        )
                    spec = AGENTS[turn_agent](run)
                    outcome = self.runner(run, spec, _chunk, handle)
                    cancelled = outcome.cancelled or handle.cancelled
                    next_task: str | None = None
                    if self.extensions is not None and ext_ctx is not None:
                        next_task = self.extensions.dispatch_run_end(
                            RunEndEvent(
                                task=run.task,
                                agent=turn_agent,
                                model=run.model,
                                cwd=run.cwd,
                                run_id=self.config.session_id,
                                returncode=outcome.returncode,
                                cancelled=cancelled,
                                iteration=iteration,
                            ),
                            ext_ctx,
                        )
                    if cancelled:
                        reply = {"result": {"stopReason": "cancelled"}}
                        break
                    if outcome.returncode != 0:
                        reply = {
                            "error": {
                                "code": -32603,
                                "message": outcome.error
                                or "The agent CLI exited with a nonzero status.",
                            }
                        }
                        break
                    if next_task:
                        current_task = next_task
                        iteration += 1
                        continue
                    reply = {"result": {"stopReason": "end_turn"}}
                    break
            except Exception:
                reply = {"error": {"code": -32603, "message": "Rio could not complete the turn."}}
            finally:
                if snap_store is not None and snap_id is not None:
                    with contextlib.suppress(SnapshotError):
                        snap_store.finalize(snap_id)
                with self.lock:
                    self.active = False
                    self.handle = None
            finish(rid, reply)

        self.thread = threading.Thread(target=_worker, name="rio-acp-prompt", daemon=True)
        self.thread.start()

    def cancel(self) -> None:
        with self.lock:
            if self.handle is not None:
                self.handle.cancel()

    def close(self) -> None:
        self.cancel()
        if self.thread is not None:
            self.thread.join(timeout=10)
        if self.broker is not None:
            self.broker.close()
            self.broker = None


class Server:
    """ACP v1 JSON-RPC server managing sessions and per-session in-memory MCP brokers."""

    def __init__(
        self,
        write: Callable[[dict[str, Any]], None],
        *,
        agent: str = "claude",
        model: str | None = None,
        thinking: str | None = None,
        runs_root: Path | None = None,
        rio_home: Path | None = None,
        runner: Runner = _default_runner,
        extensions: Sequence[Path] = (),
        extension_runtime: ExtensionRuntime | None = None,
    ) -> None:
        self.write = write
        self.agent = agent
        self.model = model
        self.thinking = thinking
        self.runs_root = runs_root or (Path.home() / ".rio" / "runs")
        self.rio_home = rio_home or (Path.home() / ".rio")
        self.runner = runner
        self.extension_paths = list(extensions)
        if extension_runtime is not None:
            self.extensions = extension_runtime
        else:
            self.extensions = ExtensionRuntime()
            discovered = discover_extension_paths(self.rio_home, extra=self.extension_paths)
            if discovered:
                self.extensions.load_paths(discovered)
                self.extension_paths = discovered
        self.initialized = False
        self.sessions: dict[str, _Session] = {}
        self.pending: set[Any] = set()
        self.lock = threading.Lock()

    def finish(self, rid: Any, reply: dict[str, Any]) -> None:
        with self.lock:
            self.write({"jsonrpc": "2.0", "id": rid, **reply})
            self.pending.discard(rid)

    def receive(self, raw: bytes) -> None:
        """Process one newline-delimited JSON-RPC frame."""
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.write(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
            )
            return
        if (
            not isinstance(msg, dict)
            or msg.get("jsonrpc") != "2.0"
            or not isinstance(msg.get("method"), str)
            or ("id" in msg and type(msg["id"]) not in (int, str, type(None)))
        ):
            self.write(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid request"},
                }
            )
            return
        method = msg["method"]
        rid = msg.get("id")
        notification = "id" not in msg
        if notification and method not in ("session/cancel", "rio/steer", "session/steer"):
            return
        if not notification:
            with self.lock:
                if rid in self.pending:
                    self.write(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {
                                "code": -32600,
                                "message": "Duplicate outstanding request id",
                            },
                        }
                    )
                    return
                self.pending.add(rid)
        try:
            params = msg.get("params", {})
            if not isinstance(params, dict):
                raise RpcError(-32602, "params must be an object.")
            result = self.dispatch(method, params, rid)
            if method == "session/prompt":
                return
            reply: dict[str, Any] = {"result": result}
        except RpcError as exc:
            reply = {"error": {"code": exc.code, "message": exc.message}}
        except ValueError:
            reply = {"error": {"code": -32602, "message": "Invalid session or MCP configuration."}}
        except Exception:
            reply = {"error": {"code": -32603, "message": "Rio could not complete the request."}}
        if not notification:
            self.finish(rid, reply)

    def dispatch(self, method: str, params: dict[str, Any], rid: Any) -> dict[str, Any]:
        if method == "initialize":
            if self.initialized:
                raise RpcError(-32600, "ACP server is already initialized.")
            version = params.get("protocolVersion")
            if not isinstance(version, int) or isinstance(version, bool) or version < 1:
                raise RpcError(-32602, "protocolVersion must be a positive integer.")
            self.initialized = True
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "agentCapabilities": {
                    "loadSession": False,
                    "promptCapabilities": {
                        "image": False,
                        "audio": False,
                        "embeddedContext": True,
                    },
                    "mcpCapabilities": {"http": True, "sse": False},
                },
                "agentInfo": {"name": "rio", "version": current_version()},
            }
        if not self.initialized:
            raise RpcError(-32002, "Server must be initialized before session calls.")
        if method == "session/new":
            return self._new_session(params)
        if method == "session/set_config_option":
            sid = _require_string(params, "sessionId")
            session = self.sessions.get(sid)
            if session is None:
                raise RpcError(-32602, f"Unknown session: {sid}.")
            config_id = _require_string(params, "configId")
            if "value" not in params:
                raise RpcError(-32602, "value is required.")
            updated = session.set_config_option(config_id, params["value"])
            return {"configOptions": updated}
        if method == "session/set_mode":
            sid = _require_string(params, "sessionId")
            session = self.sessions.get(sid)
            if session is None:
                raise RpcError(-32602, f"Unknown session: {sid}.")
            mode_id = _require_string(params, "modeId")
            session.set_mode(mode_id)
            return {}
        if method == "session/prompt":
            sid = _require_string(params, "sessionId")
            session = self.sessions.get(sid)
            if session is None:
                raise RpcError(-32602, f"Unknown session: {sid}.")
            text = parse_prompt(params.get("prompt"))
            session.prompt(rid, text, self.finish)
            return {}
        if method == "session/cancel":
            sid = _require_string(params, "sessionId")
            session = self.sessions.get(sid)
            if session is not None:
                session.cancel()
            return {}
        if method in ("rio/steer", "session/steer"):
            return self._steer_session(params)
        raise RpcError(-32601, f"Method not found: {method}.")

    def _steer_session(self, params: dict[str, Any]) -> dict[str, Any]:
        sid = _require_string(params, "sessionId")
        session = self.sessions.get(sid)
        if session is None:
            raise RpcError(-32602, f"Unknown session: {sid}.")
        raw_body = params.get("body") if isinstance(params.get("body"), str) else params.get(
            "message"
        )
        if not isinstance(raw_body, str) or not raw_body.strip() or "\x00" in raw_body:
            raise RpcError(-32602, "body or message must be a nonempty string.")
        raw_source = params.get("source", "human")
        if raw_source not in ("human", "agent", "system"):
            raise RpcError(-32602, f"Invalid steer source: {raw_source!r}.")
        source: EventSource = raw_source
        raw_kind = params.get("kind", "steer")
        if raw_kind not in ("steer", "notify"):
            raise RpcError(-32602, f"Invalid steer kind: {raw_kind!r}.")
        kind: EventKind = raw_kind
        raw_prio = params.get("priority", "high")
        if raw_prio not in ("normal", "high", "interrupt"):
            raise RpcError(-32602, f"Invalid steer priority: {raw_prio!r}.")
        priority: EventPriority = raw_prio
        raw_sender = params.get("sender")
        sender = (
            raw_sender.strip()
            if isinstance(raw_sender, str) and raw_sender.strip() and "\x00" not in raw_sender
            else source
        )
        raw_data = params.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        append_event(
            session.config.home / "inbox.jsonl",
            source=source,
            kind=kind,
            sender=sender,
            body=raw_body,
            priority=priority,
            data=data,
        )
        return {"ok": True, "sessionId": sid}

    def _new_session(self, params: dict[str, Any]) -> dict[str, Any]:
        if len(self.sessions) >= MAX_SESSIONS:
            raise RpcError(-32000, f"Session limit ({MAX_SESSIONS}) reached.")
        raw_cwd = _require_string(params, "cwd")
        cwd = Path(raw_cwd)
        if not cwd.is_absolute() or not cwd.is_dir():
            raise RpcError(-32602, "cwd must be an existing absolute directory.")
        cwd = cwd.resolve()
        client_servers = parse_mcp_servers(params.get("mcpServers"))
        configured = load_servers(self.rio_home)
        overlap = sorted(configured.keys() & client_servers.keys())
        if overlap:
            raise RpcError(-32602, f"MCP server name collision with configured servers: {overlap}.")
        session_id = uuid.uuid4().hex
        home = self.runs_root / session_id
        home.mkdir(parents=True, exist_ok=True)
        broker = _McpSocketBroker(client_servers)
        ext_mcp_names = self.extensions.mcp_servers().keys()
        all_names = sorted(configured.keys() | client_servers.keys() | ext_mcp_names)
        direct_tools = [t["name"] for t in self.extensions.direct_mcp_tools()]
        config = SessionConfig(
            session_id=session_id,
            cwd=cwd,
            home=home,
            agent=self.agent,
            model=self.model,
            thinking=self.thinking,
            mcp_socket=broker.path,
            mcp_socket_token=broker.token,
            mcp_names=all_names,
            extension_paths=self.extension_paths,
            direct_tools=direct_tools,
        )
        session = _Session(
            config,
            self.write,
            self.runner,
            broker=broker,
            snapshots_root=self.rio_home / "snapshots",
            snapshots_enabled=load_snapshots_enabled(self.rio_home),
            extensions=self.extensions,
            custom_models=load_agent_models(self.rio_home),
        )
        initial_opts = params.get("configOptions")
        if initial_opts is not None:
            if not isinstance(initial_opts, list):
                broker.close()
                raise RpcError(-32602, "configOptions must be a list.")
            try:
                for item in initial_opts:
                    if not isinstance(item, dict):
                        raise RpcError(-32602, "configOptions entries must be objects.")
                    cid = _require_string(item, "configId")
                    if "value" not in item:
                        raise RpcError(-32602, "configOptions entries require value.")
                    session.set_config_option(cid, item["value"], notify=False)
            except Exception:
                broker.close()
                raise
        broker.set_on_event(session.emit_tool_event)
        self.sessions[session_id] = session
        return {
            "sessionId": session_id,
            "configOptions": session.config_options(),
            "modes": session.mode_state(),
        }

    def close(self) -> None:
        for session in list(self.sessions.values()):
            session.cancel()
        for session in list(self.sessions.values()):
            session.close()
        self.sessions.clear()


class _StdioWire:
    """Bounded async stdout writer so a stalled client cannot block cancellation."""

    def __init__(self) -> None:
        self.queue: queue.Queue[bytes] = queue.Queue(maxsize=128)
        self.stopped = threading.Event()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="rio-acp-stdout", daemon=True)
        self.thread.start()

    def send(self, msg: dict[str, Any]) -> None:
        if self.stopped.is_set():
            return
        try:
            self.queue.put_nowait((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        except queue.Full:
            self.stopped.set()

    def _loop(self) -> None:
        fd = sys.stdout.fileno()
        os.set_blocking(fd, False)
        try:
            while not self.stopped.is_set():
                try:
                    data = memoryview(self.queue.get(timeout=0.1))
                except queue.Empty:
                    if self.done.is_set():
                        return
                    continue
                deadline = time.monotonic() + 5
                while data and not self.stopped.is_set():
                    if time.monotonic() > deadline:
                        self.stopped.set()
                        break
                    if select.select([], [fd], [], 0.1)[1]:
                        try:
                            data = data[os.write(fd, data) :]
                        except BlockingIOError:
                            continue
        except OSError:
            self.stopped.set()


def serve(
    *,
    agent: str = "claude",
    model: str | None = None,
    thinking: str | None = None,
    extensions: Sequence[Path] = (),
) -> int:
    """Serve ACP v1 on stdin/stdout until EOF, SIGTERM, or client disconnect."""
    wire = _StdioWire()
    server = Server(wire.send, agent=agent, model=model, thinking=thinking, extensions=extensions)
    buffer = b""
    previous = signal.getsignal(signal.SIGTERM)

    def _stop(*_: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _stop)
    try:
        fd = sys.stdin.fileno()
        while not wire.stopped.is_set():
            if not select.select([fd], [], [], 0.1)[0]:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                if len(raw) > MAX_BYTES:
                    raise RpcError(-32600, "ACP message exceeds 16 MiB.")
                if raw.strip():
                    server.receive(raw)
            if len(buffer) > MAX_BYTES:
                raise RpcError(-32600, "ACP message exceeds 16 MiB.")
    except RpcError as exc:
        wire.send(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": exc.code, "message": exc.message},
            }
        )
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        with contextlib.suppress(KeyboardInterrupt):
            server.close()
        wire.done.set()
        wire.thread.join(timeout=6)
        signal.signal(signal.SIGTERM, previous)
    return 0
