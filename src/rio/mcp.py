"""A stdio MCP server exposing Rio's Small Python codemode tool and the Skills extension."""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, TextIO

from rio import tools
from rio._util import CallScope, ensure_private_dir
from rio.cmd import CmdManager
from rio.extensions.runtime import ExtensionRuntime
from rio.extensions.types import (
    AfterPythonEvent,
    BeforePythonEvent,
    ExtensionBlockedError,
    ExtensionContext,
    InboxHookEvent,
    SessionShutdownEvent,
    SessionStartEvent,
)
from rio.hooks import HookConfig, install_hooks, load_hooks
from rio.inbox import (
    EventInbox,
    EventRecord,
    format_piggyback,
    parse_steer_params,
)
from rio.mcp_client import McpClient, McpServerConfig
from rio.mcp_skills import SKILLS_EXTENSION, SkillCatalog
from rio.net import NetManager
from rio.version import current_version
from rio.vfs import RioVfs

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
# The OAFS tree as read-only MCP resources: oafs:///srv/oafs, oafs:///cmd/, ...
OAFS_URI_PREFIX = "oafs:///"
OAFS_READ_TIMEOUT_S = 30
OAFS_ROOT_RESOURCE: dict[str, Any] = {
    "uri": OAFS_URI_PREFIX,
    "name": "oafs",
    "title": "Open Agent File System root",
    "description": "Read-only view of the OAFS tree that the python tool reaches via open('/').",
    "mimeType": "text/plain",
}
OAFS_RESOURCE_TEMPLATE: dict[str, Any] = {
    "uriTemplate": "oafs:///{+path}",
    "name": "oafs-path",
    "title": "OAFS path",
    "description": "Read any OAFS path, e.g. oafs:///srv/oafs, oafs:///cmd/, oafs:///doc/oafs.",
    "mimeType": "text/plain",
}


def _python_title(args: Any, limit: int = 60) -> str:
    if isinstance(args, dict):
        code = args.get("code")
        if isinstance(code, str):
            for line in code.splitlines():
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    summary = stripped if len(stripped) <= limit else stripped[: limit - 3] + "..."
                    return f"python: {summary}"
    return "python"


def _raw_tool_input(args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    code = args.get("code")
    if isinstance(code, str):
        out["code"] = code[:4000]
    timeout_s = args.get("timeout_s")
    if isinstance(timeout_s, int) and not isinstance(timeout_s, bool):
        out["timeout_s"] = timeout_s
    return out


class Server:
    """Answer MCP JSON-RPC requests with ``python`` codemode and the Skills extension."""

    def __init__(
        self,
        cwd: Path,
        out: Path,
        servers: dict[str, McpServerConfig] | None = None,
        *,
        skills_dirs: list[Path] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        hooks: HookConfig | None = None,
        inbox: EventInbox | None = None,
        extensions: ExtensionRuntime | None = None,
    ) -> None:
        self.cwd = cwd
        self.out = out
        self.calls = 0
        self._call_lock = threading.Lock()
        self._instance_id = uuid.uuid4().hex[:8]
        self._on_event = on_event
        run_dir = out.parent if out.name == "out" else out
        self.inbox = inbox if inbox is not None else EventInbox(run_dir, cwd)
        hook_config = hooks if hooks is not None else load_hooks()
        if extensions is None and hook_config.enabled:
            extensions = ExtensionRuntime()
        if extensions is not None:
            install_hooks(extensions, hook_config, cwd)
        self.extensions = extensions
        self.ext_ctx: ExtensionContext | None = (
            ExtensionContext(
                cwd=cwd,
                run_dir=run_dir,
                run_id=self.inbox.run_id,
                mode="mcp",
                runtime=extensions,
                inbox=self.inbox,
            )
            if extensions is not None
            else None
        )
        # Extension-registered MCP servers fill in behind user/session configured servers.
        merged_servers: dict[str, McpServerConfig] = {}
        if extensions is not None:
            merged_servers.update(extensions.mcp_servers())
        if servers:
            merged_servers.update(servers)
        self.mcp_client = McpClient(
            merged_servers,
            on_notification=self.inbox.push_mcp_notification,
            extensions=extensions,
            ext_ctx=self.ext_ctx,
        )
        self.cmd_manager = CmdManager(
            cwd,
            out,
            on_event=on_event,
            extensions=extensions,
            ext_ctx=self.ext_ctx,
        )
        self.net_manager = NetManager()
        self.skills = SkillCatalog(cwd, roots=skills_dirs)
        self.vfs = RioVfs(
            cwd,
            self.mcp_client,
            self.cmd_manager,
            skills=self.skills,
            inbox=self.inbox,
            extensions=self.extensions,
            ext_ctx=self.ext_ctx,
            net_manager=self.net_manager,
        )
        if self.extensions is not None and self.ext_ctx is not None:
            self.extensions.dispatch_session_start(
                SessionStartEvent(cwd=cwd.resolve(), run_id=self.inbox.run_id, out_dir=out),
                self.ext_ctx,
            )

    def _emit(self, event: dict[str, Any]) -> None:
        if self._on_event is not None:
            with suppress(Exception):
                self._on_event(event)

    def _capabilities(self) -> dict[str, Any]:
        return {
            "tools": {},
            "resources": {},
            "extensions": {SKILLS_EXTENSION: {"directoryRead": True}},
        }

    def _ingest_steer(self, params: dict[str, Any]) -> dict[str, Any]:
        parsed = parse_steer_params(params, default_source="agent", strict_enums=False)
        rec = self.inbox.push(
            source=parsed.source,
            kind=parsed.kind,
            sender=parsed.sender,
            body=parsed.body,
            priority=parsed.priority,
            data=parsed.data,
        )
        return {"ok": True, "id": rec.id}

    def handle(
        self, message: dict[str, Any], cancel: threading.Event | None = None
    ) -> dict[str, Any] | None:
        """Return the response to one message, or ``None`` for a notification.

        Setting ``cancel`` stops a running ``tools/call``.
        """
        if "id" not in message:
            return None
        rid = message["id"]
        method = message.get("method")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _error(rid, -32602, "params must be an object")
        if method in ("initialize", "server/discover"):
            result: dict[str, Any] = {
                "protocolVersion": _negotiate_version(params.get("protocolVersion")),
                "capabilities": self._capabilities(),
                "serverInfo": {"name": "rio", "version": current_version()},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            extra_tools = self.extensions.direct_mcp_tools() if self.extensions is not None else []
            result = {"tools": [tools.PYTHON, *extra_tools]}
        elif method == "tools/call":
            result = self._run_tool(params.get("name"), params.get("arguments") or {}, cancel)
        elif method == "skills/list":
            cursor = params.get("cursor")
            result = self.skills.list_skills(cursor=cursor if isinstance(cursor, str) else None)
        elif method == "skills/get":
            uri = _require_str(params, "uri")
            if uri is None:
                return _error(rid, -32602, "uri must be a nonempty string")
            skill = self.skills.get_skill(uri)
            if skill is None:
                return _error(rid, -32602, f"Unknown skill: {uri}")
            result = skill
        elif method == "resources/list":
            result = {"resources": [OAFS_ROOT_RESOURCE, *self.skills.list_resources()]}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": [OAFS_RESOURCE_TEMPLATE]}
        elif method == "resources/read":
            uri = _require_str(params, "uri")
            if uri is None:
                return _error(rid, -32602, "uri must be a nonempty string")
            if uri.startswith(OAFS_URI_PREFIX):
                return self._read_oafs(rid, uri)
            resource = self.skills.read_resource(uri)
            if resource is None:
                return _error(rid, -32602, f"Unknown resource: {uri}")
            result = resource
        elif method == "resources/directory/read":
            uri = _require_str(params, "uri")
            if uri is None:
                return _error(rid, -32602, "uri must be a nonempty string")
            listing = self.skills.read_directory(uri)
            if listing is None:
                return _error(rid, -32602, f"Unknown directory resource: {uri}")
            result = listing
        elif method == "rio/steer":
            try:
                result = self._ingest_steer(params)
            except ValueError as exc:
                return _error(rid, -32602, str(exc))
        else:
            return _error(rid, -32601, f"Method not found: {method}")
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def _read_oafs(self, rid: Any, uri: str) -> dict[str, Any]:
        """Serve ``resources/read`` for ``oafs:///<path>`` from the same tree codemode sees."""
        path = "/" + uri.removeprefix(OAFS_URI_PREFIX)
        scope = CallScope(time.monotonic() + OAFS_READ_TIMEOUT_S)
        try:
            text = self.vfs.read(path, scope)
        except FileNotFoundError as exc:
            return _error(rid, -32002, f"Resource not found: {uri} ({exc})")
        except (PermissionError, ValueError, NotADirectoryError) as exc:
            return _error(rid, -32602, str(exc))
        except OSError as exc:
            return _error(rid, -32603, str(exc))
        mime = "application/json" if path == "/srv/oafs" else "text/plain"
        content = {"uri": uri, "mimeType": mime, "text": text}
        return {"jsonrpc": "2.0", "id": rid, "result": {"contents": [content]}}

    def _filter_inbox_events(self, events: list[EventRecord]) -> list[EventRecord]:
        if self.extensions is None or self.ext_ctx is None:
            return events
        kept: list[EventRecord] = []
        for event in events:
            hook_ev = InboxHookEvent(
                event_id=event.id,
                source=event.source,
                kind=event.kind,
                sender=event.sender,
                priority=event.priority,
                body=event.body,
                data=event.data,
            )
            processed = self.extensions.dispatch_inbox_event(hook_ev, self.ext_ctx)
            if processed is None:
                continue
            kept.append(replace(event, body=processed.body))
        return kept

    def _finish_tool_call(self, tool_call_id: str, text: str, error: bool) -> dict[str, Any]:
        self._emit(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": tool_call_id,
                "status": "failed" if error else "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": text}}],
                "rawOutput": {"text": text, "isError": error},
            }
        )
        return {"content": [{"type": "text", "text": text}], "isError": error}

    def _run_direct_extension_tool(self, name: str, args: Any) -> dict[str, Any]:
        assert self.extensions is not None and self.ext_ctx is not None
        tool_call_id = f"rio-ext-{self._instance_id}-{uuid.uuid4().hex[:6]}"
        call_args = args if isinstance(args, dict) else {}
        self._emit(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": tool_call_id,
                "title": name,
                "kind": "other",
                "status": "in_progress",
                "rawInput": call_args,
            }
        )
        try:
            value = self.extensions.execute_tool(name, call_args, self.ext_ctx, direct_only=True)
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            error = False
        except Exception as exc:
            text = str(exc)
            error = True
        return self._finish_tool_call(tool_call_id, text, error)

    def _run_tool(
        self, name: Any, args: Any, cancel: threading.Event | None = None
    ) -> dict[str, Any]:
        if name != "python":
            if (
                isinstance(name, str)
                and self.extensions is not None
                and self.ext_ctx is not None
                and (tool := self.extensions.get_tool(name)) is not None
                and tool.exposure == "direct"
            ):
                return self._run_direct_extension_tool(name, args)
            tool_call_id = f"rio-err-{self._instance_id}-{uuid.uuid4().hex[:6]}"
            self._emit(
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": tool_call_id,
                    "title": str(name),
                    "kind": "other",
                    "status": "in_progress",
                }
            )
            return self._finish_tool_call(tool_call_id, f"unknown tool {name}", True)
        with self._call_lock:
            self.calls += 1
            call_num = self.calls
            ensure_private_dir(self.out)
        call_args: dict[str, Any] = dict(args) if isinstance(args, dict) else {}
        tool_call_id = f"rio-py-{self._instance_id}-{call_num:04d}"
        self._emit(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": tool_call_id,
                "title": _python_title(call_args),
                "kind": "execute",
                "status": "in_progress",
                "rawInput": _raw_tool_input(call_args),
            }
        )
        blocked_text: str | None = None
        if (
            self.extensions is not None
            and self.ext_ctx is not None
            and isinstance(call_args.get("code"), str)
        ):
            raw_timeout = call_args.get("timeout_s", tools.DEFAULT_TIMEOUT_S)
            t_s = (
                raw_timeout
                if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool)
                else tools.DEFAULT_TIMEOUT_S
            )
            try:
                checked = self.extensions.dispatch_before_python(
                    BeforePythonEvent(code=call_args["code"], timeout_s=t_s, call_num=call_num),
                    self.ext_ctx,
                )
                call_args["code"] = checked.code
                call_args["timeout_s"] = checked.timeout_s
            except ExtensionBlockedError as exc:
                blocked_text = str(exc)

        if blocked_text is not None:
            text, error = blocked_text, True
        else:
            text, error = tools.call(
                call_args,
                self.cwd,
                self.out / f"{call_num:04d}.txt",
                vfs=self.vfs,
                cancel=cancel,
            )
            if self.extensions is not None and self.ext_ctx is not None:
                after = self.extensions.dispatch_after_python(
                    AfterPythonEvent(
                        code=str(call_args.get("code", "")),
                        output=text,
                        is_error=error,
                        call_num=call_num,
                    ),
                    self.ext_ctx,
                )
                text, error = after.output, after.is_error

        undelivered = self._filter_inbox_events(self.inbox.drain_undelivered())
        if undelivered:
            notice = format_piggyback(undelivered)
            lines = text.splitlines()
            if lines and lines[-1].startswith("[") and lines[-1].endswith("]"):
                text = "\n".join([*lines[:-1], notice, lines[-1]])
            else:
                text = f"{text}\n{notice}" if text else notice
        return self._finish_tool_call(tool_call_id, text, error)

    def close(self) -> None:
        """Shut down extensions, kill jobs, and close MCP clients and inbox."""
        if self.extensions is not None and self.ext_ctx is not None:
            self.extensions.dispatch_session_shutdown(
                SessionShutdownEvent(cwd=self.cwd.resolve(), run_id=self.inbox.run_id),
                self.ext_ctx,
            )
        self.net_manager.close()
        self.cmd_manager.close()
        self.mcp_client.close()
        self.inbox.close()


def _negotiate_version(requested: Any) -> str:
    """Echo a supported client version; otherwise answer with the latest one (MCP lifecycle)."""
    return requested if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION


def _require_str(params: dict[str, Any], key: str) -> str | None:
    value = params.get(key)
    return value if isinstance(value, str) and value else None


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


MAX_MCP_LINE_BYTES = 16 * 1024 * 1024


def serve(server: Server, reader: TextIO = sys.stdin, writer: TextIO = sys.stdout) -> None:
    """Serve newline-delimited JSON-RPC until the client closes stdin.

    ``tools/call`` runs on one worker thread so ``ping`` and ``notifications/cancelled``
    are still read while a call runs. A cancelled call is stopped and gets no response.
    On EOF, running calls finish; on an exception (SIGTERM, Ctrl-C) they are cancelled.
    """
    write_lock = threading.Lock()
    inflight: dict[str, threading.Event] = {}
    calls = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rio-mcp-call")

    def send(response: dict[str, Any]) -> None:
        with write_lock:
            writer.write(json.dumps(response) + "\n")
            writer.flush()

    def run_call(message: dict[str, Any], key: str, cancel: threading.Event) -> None:
        response: dict[str, Any] | None
        try:
            response = None if cancel.is_set() else server.handle(message, cancel)
        except Exception as exc:
            response = _error(message["id"], -32603, f"Internal error: {exc}")
        finally:
            inflight.pop(key, None)
        if response is not None and not cancel.is_set():
            send(response)

    clean = False
    try:
        while True:
            line = reader.readline(MAX_MCP_LINE_BYTES + 1)
            if not line:
                clean = True
                break
            if len(line) > MAX_MCP_LINE_BYTES:
                # Discard the rest of this message so its tail is not parsed as new ones.
                while line and not line.endswith("\n"):
                    line = reader.readline(MAX_MCP_LINE_BYTES)
                send(_error(None, -32600, "MCP message exceeds 16 MiB."))
                continue
            if not line.strip():
                continue
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("expected a JSON object")
            except ValueError as exc:
                send(_error(None, -32700, f"Parse error: {exc}"))
                continue
            method = message.get("method")
            if method == "notifications/cancelled":
                params = message.get("params")
                if isinstance(params, dict) and "requestId" in params:
                    event = inflight.get(json.dumps(params["requestId"]))
                    if event is not None:
                        event.set()
                continue
            if method == "tools/call" and "id" in message:
                key = json.dumps(message["id"])
                cancel = threading.Event()
                inflight[key] = cancel
                calls.submit(run_call, message, key, cancel)
                continue
            response = server.handle(message)
            if response is not None:
                send(response)
    finally:
        if not clean:
            for event in list(inflight.values()):
                event.set()
        calls.shutdown(wait=True)
        server.close()
