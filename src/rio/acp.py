"""Agent Client Protocol (ACP v1) server over stdio JSON-RPC 2.0.

Editors such as Zed and JetBrains start ``rio acp`` as a local subprocess and
exchange newline-delimited JSON-RPC on stdin/stdout. Each prompt runs the
selected agent CLI headless with Rio's Small Python codemode MCP server and
streams output back through ``session/update`` notifications.

Client-supplied per-session ``mcpServers`` never touch disk: they are held in
memory and served to ``rio mcp`` over a private ``0600`` Unix domain socket
authenticated with a per-session ``RIO_MCP_SOCKET_TOKEN`` (which ``rio.shellenv``
strips from ``/cmd/`` subprocesses).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import select
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rio._util import (
    config_dir,
    ensure_private_dir,
    stage_launch_files,
    state_dir,
    terminate_process_group,
)
from rio.acp_broker import McpSocketBroker as _McpSocketBroker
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
    validate_agent_thinking,
)
from rio.extensions.runtime import ExtensionRuntime, discover_extension_paths
from rio.extensions.types import ExtensionBlockedError, ExtensionContext
from rio.inbox import deliver_event, parse_steer_params
from rio.mcp_client import (
    McpServerConfig,
    load_servers,
    valid_http_header,
    valid_http_url,
    valid_server_name,
)
from rio.meter import Meter
from rio.snapshots import SnapshotError, SnapshotStore, load_snapshots_enabled
from rio.version import current_version
from rio.watchdog import load_idle_s, watch

log = logging.getLogger(__name__)

# ACP reserves un-prefixed methods; custom extensions start with "_".
STEER_METHOD = "_rio/steer"

PROTOCOL_VERSION = 1
MAX_BYTES = 16 * 1024 * 1024
MAX_SESSIONS = 64
MAX_MCP_SERVERS = 64


def _rpc_error(code: int, message: str, rid: Any = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _agent_entries(id_key: str) -> list[dict[str, Any]]:
    search_path = fallback_path(os.environ.get("PATH"))
    entries: list[dict[str, Any]] = []
    for name, spec in AGENT_SPECS.items():
        installed = resolve_executable(name, path=search_path) is not None
        desc = spec.description if installed else f"{spec.description} (not found on PATH)"
        entries.append({id_key: name, "name": spec.label, "description": desc})
    return entries


class RpcError(Exception):
    """Protocol-level JSON-RPC error."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class PromptResult:
    """Outcome of running one agent CLI invocation for an ACP prompt."""

    returncode: int
    cancelled: bool = False
    error: str | None = None


@dataclass
class SessionConfig:
    """Configuration for one ACP session (updated safely via ``session/set_config_option``)."""

    session_id: str
    cwd: Path
    home: Path
    agent: str
    model: str | None = None
    thinking: str | None = None
    mcp_socket: Path | None = None
    mcp_socket_token: str | None = None
    mcp_names: list[str] = field(default_factory=list)
    mcp_configs: list[Path] = field(default_factory=list)
    extension_paths: list[Path] = field(default_factory=list)
    extension_flags: dict[str, bool | str] = field(default_factory=dict)
    direct_tools: list[str] = field(default_factory=list)


def _valid_model_id(value: str) -> bool:
    return (
        bool(value)
        and not value.startswith("-")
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
                terminate_process_group(proc)
                return False
            return True

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            if self._proc is not None and self._proc.poll() is None:
                terminate_process_group(self._proc)

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled


def _run_launch(
    spec: Launch,
    cwd: Path,
    on_chunk: Callable[[str], None],
    handle: _ProcessHandle,
) -> PromptResult:
    """Write launch files, stream stdout from the agent CLI, and always restore files."""
    with stage_launch_files(spec.files, cwd=cwd):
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
        boolean_options: bool = True,
    ) -> None:
        self.config = config
        self.boolean_options = boolean_options
        self.last_used = time.monotonic()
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
        with self.lock:
            current_agent = self.config.agent
        return {"currentModeId": current_agent, "availableModes": _agent_entries("id")}

    def config_options(self) -> list[dict[str, Any]]:
        """Build ACP v1 ``configOptions`` for agent, model, thinking, snapshots, and extensions."""
        with self.lock:
            agent = self.config.agent
            model = self.config.model
            thinking = self.config.thinking
            snapshots = self.snapshots_enabled
            ext_flags = dict(self.config.extension_flags)

        agent_opts = _agent_entries("value")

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
            self._bool_option(
                "snapshots",
                "Workspace Snapshots",
                "Capture a git-safe workspace snapshot before each turn.",
                snapshots,
                category="model_config",
            )
        )

        if self.extensions is not None:
            for flag in self.extensions.flags():
                if flag.flag_type == "bool":
                    options.append(
                        self._bool_option(
                            f"ext:{flag.name}",
                            flag.name,
                            flag.description or f"Extension flag ({flag.extension}).",
                            bool(ext_flags.get(flag.name, flag.default)),
                            category="model_config",
                        )
                    )
        return options

    def _bool_option(
        self, option_id: str, name: str, description: str, value: bool, *, category: str
    ) -> dict[str, Any]:
        """A ``boolean`` option, or an on/off ``select`` for clients without boolean support."""
        option: dict[str, Any] = {
            "id": option_id,
            "name": name,
            "description": description,
            "category": category,
        }
        if self.boolean_options:
            return {**option, "type": "boolean", "currentValue": value}
        return {
            **option,
            "type": "select",
            "currentValue": "on" if value else "off",
            "options": [{"value": "on", "name": "On"}, {"value": "off", "name": "Off"}],
        }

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
                if not isinstance(value, str):
                    raise RpcError(-32602, "thought_level must be a string.")
                target = None if value == "default" else value
                if target is None and not AGENT_SPECS[self.config.agent].thinking_levels:
                    raise RpcError(
                        -32602,
                        f"{AGENT_SPECS[self.config.agent].label} does not support thought_level.",
                    )
                try:
                    validate_agent_thinking(self.config.agent, target)
                except ValueError as exc:
                    raise RpcError(-32602, str(exc)) from None
                self.config.thinking = target
            elif config_id == "snapshots":
                self.snapshots_enabled = _as_bool(config_id, value)
            elif config_id.startswith("ext:") and self.extensions is not None:
                flag_name = config_id[4:]
                known = {f.name: f for f in self.extensions.flags()}
                flag_def = known.get(flag_name)
                if flag_def is None or flag_def.flag_type != "bool":
                    raise RpcError(-32602, f"Unknown configId: {config_id!r}.")
                self.config.extension_flags[flag_name] = _as_bool(config_id, value)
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
                    flag_overrides=turn_ext_flags,
                )
                if self.extensions is not None
                else None
            )

            with contextlib.suppress(OSError):
                Meter().write(self.config.home)
            idle_s = load_idle_s()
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
                        mcp_configs=self.config.mcp_configs,
                        extensions=self.config.extension_paths,
                        extension_flags=turn_ext_flags,
                        direct_tools=self.config.direct_tools,
                    )
                    if self.extensions is not None and ext_ctx is not None:
                        try:
                            run = self.extensions.prepare_run(
                                run,
                                agent=turn_agent,
                                run_id=self.config.session_id,
                                iteration=iteration,
                                ctx=ext_ctx,
                            )
                        except ExtensionBlockedError as exc:
                            reply = {"error": {"code": -32603, "message": str(exc)}}
                            break
                    spec = AGENTS[turn_agent](run)
                    with watch(self.config.home, idle_s, on_stall=handle.cancel) as dog:
                        outcome = self.runner(run, spec, dog.wrap(_chunk), handle)
                    if dog.stalled:
                        reply = {
                            "error": {
                                "code": -32603,
                                "message": f"Rio stopped {turn_agent} after {idle_s}s "
                                "without progress.",
                            }
                        }
                        break
                    cancelled = outcome.cancelled or handle.cancelled
                    next_task = (
                        self.extensions.finish_run(
                            run,
                            agent=turn_agent,
                            run_id=self.config.session_id,
                            returncode=outcome.returncode,
                            cancelled=cancelled,
                            iteration=iteration,
                            ctx=ext_ctx,
                        )
                        if self.extensions is not None and ext_ctx is not None
                        else None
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
                log.debug("ACP prompt worker failed", exc_info=True)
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
        mcp_configs: Sequence[Path] = (),
        extensions: Sequence[Path] = (),
        extension_runtime: ExtensionRuntime | None = None,
    ) -> None:
        self.write = write
        self.agent = agent
        self.model = model
        self.thinking = thinking
        self.runs_root = runs_root or (state_dir() / "runs")
        self.rio_home = rio_home or config_dir()
        self.runner = runner
        self.mcp_configs = [Path(p).expanduser().resolve() for p in mcp_configs]
        if self.mcp_configs:
            # Validate explicit --mcp-config paths fail-closed on startup.
            load_servers(self.rio_home, extra_configs=self.mcp_configs)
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
        self.boolean_options = False
        self.sessions: dict[str, _Session] = {}
        self.pending: set[Any] = set()
        self.lock = threading.Lock()

    def finish(self, rid: Any, reply: dict[str, Any]) -> None:
        with self.lock:
            self.write({"jsonrpc": "2.0", "id": rid, **reply})
            self.pending.discard(rid)

    def _require_session(self, params: dict[str, Any]) -> tuple[str, _Session]:
        sid = _require_string(params, "sessionId")
        session = self.sessions.get(sid)
        if session is None:
            raise RpcError(-32602, f"Unknown session: {sid}.")
        session.last_used = time.monotonic()
        return sid, session

    def receive(self, raw: bytes) -> None:
        """Process one newline-delimited JSON-RPC frame."""
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self.write(_rpc_error(-32700, "Parse error"))
            return
        if (
            not isinstance(msg, dict)
            or msg.get("jsonrpc") != "2.0"
            or not isinstance(msg.get("method"), str)
            or ("id" in msg and type(msg["id"]) not in (int, str, type(None)))
        ):
            self.write(_rpc_error(-32600, "Invalid request"))
            return
        method = msg["method"]
        rid = msg.get("id")
        notification = "id" not in msg
        if notification and method not in ("session/cancel", STEER_METHOD):
            return
        if not notification:
            with self.lock:
                if rid in self.pending:
                    self.write(_rpc_error(-32600, "Duplicate outstanding request id"))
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
            log.debug("ACP request %s failed", method, exc_info=True)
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
            self.boolean_options = _client_supports_boolean_options(params)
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
                    "sessionCapabilities": {"close": {}},
                },
                "agentInfo": {"name": "rio", "version": current_version()},
            }
        if not self.initialized:
            raise RpcError(-32002, "Server must be initialized before session calls.")
        if method == "session/new":
            return self._new_session(params)
        if method == "session/set_config_option":
            _, session = self._require_session(params)
            config_id = _require_string(params, "configId")
            if "value" not in params:
                raise RpcError(-32602, "value is required.")
            return {"configOptions": session.set_config_option(config_id, params["value"])}
        if method == "session/set_mode":
            _, session = self._require_session(params)
            session.set_mode(_require_string(params, "modeId"))
            return {}
        if method == "session/prompt":
            _, session = self._require_session(params)
            session.prompt(rid, parse_prompt(params.get("prompt")), self.finish)
            return {}
        if method == "session/cancel":
            sid = _require_string(params, "sessionId")
            target = self.sessions.get(sid)
            if target is not None:
                target.cancel()
            return {}
        if method == "session/close":
            closing = self.sessions.pop(_require_string(params, "sessionId"), None)
            if closing is not None:
                _close_in_background(closing)
            return {}
        if method == STEER_METHOD:
            return self._steer_session(params)
        raise RpcError(-32601, f"Method not found: {method}.")

    def _steer_session(self, params: dict[str, Any]) -> dict[str, Any]:
        sid, session = self._require_session(params)
        try:
            payload = parse_steer_params(params)
        except ValueError as exc:
            raise RpcError(-32602, str(exc)) from None
        try:
            deliver_event(
                session.config.home,
                source=payload.source,
                kind=payload.kind,
                sender=payload.sender,
                body=payload.body,
                priority=payload.priority,
                data=payload.data,
            )
        except ValueError as exc:
            raise RpcError(-32602, str(exc)) from None
        return {"ok": True, "sessionId": sid}

    def _new_session(self, params: dict[str, Any]) -> dict[str, Any]:
        if len(self.sessions) >= MAX_SESSIONS:
            idle = [(s.last_used, sid) for sid, s in self.sessions.items() if not s.active]
            if not idle:
                raise RpcError(-32000, f"Session limit ({MAX_SESSIONS}) reached.")
            _close_in_background(self.sessions.pop(min(idle)[1]))
        raw_cwd = _require_string(params, "cwd")
        cwd = Path(raw_cwd)
        if not cwd.is_absolute() or not cwd.is_dir():
            raise RpcError(-32602, "cwd must be an existing absolute directory.")
        cwd = cwd.resolve()
        client_servers = parse_mcp_servers(params.get("mcpServers"))
        configured = load_servers(self.rio_home, extra_configs=self.mcp_configs, cwd=cwd)
        overlap = sorted(configured.keys() & client_servers.keys())
        if overlap:
            raise RpcError(-32602, f"MCP server name collision with configured servers: {overlap}.")
        session_id = uuid.uuid4().hex
        ensure_private_dir(self.runs_root)
        home = ensure_private_dir(self.runs_root / session_id)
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
            mcp_configs=self.mcp_configs,
            extension_paths=self.extension_paths,
            direct_tools=direct_tools,
        )
        session = _Session(
            config,
            self.write,
            self.runner,
            broker=broker,
            snapshots_root=state_dir() / "snapshots",
            snapshots_enabled=load_snapshots_enabled(self.rio_home),
            extensions=self.extensions,
            custom_models=load_agent_models(self.rio_home),
            boolean_options=self.boolean_options,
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


def _client_supports_boolean_options(params: dict[str, Any]) -> bool:
    """Whether ``clientCapabilities.session.configOptions.boolean`` was advertised."""
    node: Any = params.get("clientCapabilities")
    for key in ("session", "configOptions", "boolean"):
        if not isinstance(node, dict):
            return False
        node = node.get(key)
    return isinstance(node, dict)


def _as_bool(config_id: str, value: Any) -> bool:
    """Accept a ``boolean`` option value or its ``on``/``off`` select fallback."""
    if isinstance(value, bool):
        return value
    if value in ("on", "off"):
        return value == "on"
    raise RpcError(-32602, f"{config_id} must be a boolean or 'on'/'off'.")


def _close_in_background(session: _Session) -> None:
    """Cancel and release a session without blocking the JSON-RPC read loop."""
    session.cancel()
    threading.Thread(target=session.close, name="rio-acp-close", daemon=True).start()


class _StdioWire:
    """Async stdout writer with backpressure: producers wait for a slow client.

    Only a broken pipe or write error stops the wire; a client that is merely slow
    to read makes ``send`` wait instead of ending the server.
    """

    def __init__(self, write_fd: int | None = None) -> None:
        self.queue: queue.Queue[bytes] = queue.Queue(maxsize=1024)
        self.stopped = threading.Event()
        self.done = threading.Event()
        self._fd = sys.stdout.fileno() if write_fd is None else write_fd
        self.thread = threading.Thread(target=self._loop, name="rio-acp-stdout", daemon=True)
        self.thread.start()

    def send(self, msg: dict[str, Any]) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        while not self.stopped.is_set():
            try:
                self.queue.put(data, timeout=0.1)
                return
            except queue.Full:
                continue

    def _loop(self) -> None:
        fd = self._fd
        try:
            while not self.stopped.is_set():
                try:
                    data = memoryview(self.queue.get(timeout=0.1))
                except queue.Empty:
                    if self.done.is_set():
                        return
                    continue
                while data:
                    data = data[os.write(fd, data) :]
        except OSError:
            self.stopped.set()


def serve(
    *,
    agent: str = "claude",
    model: str | None = None,
    thinking: str | None = None,
    mcp_configs: Sequence[Path] = (),
    extensions: Sequence[Path] = (),
) -> int:
    """Serve ACP v1 on stdin/stdout until EOF, SIGTERM, or client disconnect."""
    wire = _StdioWire()
    server = Server(
        wire.send,
        agent=agent,
        model=model,
        thinking=thinking,
        mcp_configs=mcp_configs,
        extensions=extensions,
    )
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
        wire.send(_rpc_error(exc.code, exc.message))
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        with contextlib.suppress(KeyboardInterrupt):
            server.close()
        wire.done.set()
        wire.thread.join(timeout=6)
        signal.signal(signal.SIGTERM, previous)
    return 0
