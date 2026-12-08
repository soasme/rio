"""A stdio MCP server exposing Rio's Small Python codemode tool, Tasks, and Skills extensions."""

from __future__ import annotations

import json
import sys
import threading
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

from rio import tools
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
from rio.hooks import HookRunner, load_hooks
from rio.inbox import (
    EventInbox,
    EventKind,
    EventPriority,
    EventRecord,
    EventSource,
    format_piggyback,
)
from rio.mcp_client import McpClient, McpServerConfig
from rio.mcp_skills import SKILLS_EXTENSION, SkillCatalog
from rio.mcp_tasks import TASKS_EXTENSION, TaskManager, client_supports_tasks
from rio.version import current_version

PROTOCOL_VERSION = "2025-06-18"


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
    """Answer MCP JSON-RPC requests with ``python`` codemode, Tasks, and Skills extensions."""

    def __init__(
        self,
        cwd: Path,
        out: Path,
        servers: dict[str, McpServerConfig] | None = None,
        *,
        skills_dirs: list[Path] | None = None,
        async_tasks: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        hooks: HookRunner | None = None,
        inbox: EventInbox | None = None,
        extensions: ExtensionRuntime | None = None,
    ) -> None:
        self.cwd = cwd
        self.out = out
        self.calls = 0
        self._call_lock = threading.Lock()
        self._instance_id = uuid.uuid4().hex[:8]
        self._on_event = on_event
        self.hooks = hooks if hooks is not None else HookRunner(load_hooks(), cwd=cwd)
        run_dir = out.parent if out.name == "out" else out
        self.inbox = inbox if inbox is not None else EventInbox(run_dir, cwd)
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
            hooks=self.hooks,
            on_notification=self.inbox.push_mcp_notification,
            extensions=extensions,
            ext_ctx=self.ext_ctx,
        )
        self.cmd_manager = CmdManager(
            cwd,
            out,
            on_event=on_event,
            hooks=self.hooks,
            extensions=extensions,
            ext_ctx=self.ext_ctx,
        )
        self.tasks = TaskManager()
        self.skills = SkillCatalog(cwd, roots=skills_dirs)
        self.async_tasks = async_tasks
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
            "extensions": {
                TASKS_EXTENSION: {},
                SKILLS_EXTENSION: {"directoryRead": True},
            },
        }

    def _ingest_steer(self, params: dict[str, Any]) -> dict[str, Any]:
        raw_body = params.get("body") if isinstance(params.get("body"), str) else params.get(
            "message"
        )
        if not isinstance(raw_body, str) or not raw_body.strip():
            raise ValueError("body or message must be a nonempty string")
        raw_source = params.get("source", "agent")
        source: EventSource = (
            raw_source if raw_source in ("human", "agent", "mcp", "system") else "agent"
        )
        raw_kind = params.get("kind", "steer")
        kind: EventKind = (
            raw_kind if raw_kind in ("steer", "notify", "mcp_notification") else "steer"
        )
        raw_prio = params.get("priority", "high")
        priority: EventPriority = (
            raw_prio if raw_prio in ("normal", "high", "interrupt") else "high"
        )
        sender = params.get("sender")
        sender_str = sender if isinstance(sender, str) and sender.strip() else source
        raw_data = params.get("data")
        data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
        rec = self.inbox.push(
            source=source,
            kind=kind,
            sender=sender_str,
            body=raw_body,
            priority=priority,
            data=data,
        )
        return {"ok": True, "id": rec.id}

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Return the response to one message, or ``None`` for a notification."""
        if "id" not in message:
            if message.get("method") == "notifications/rio/steer":
                params = message.get("params")
                if isinstance(params, dict):
                    with suppress(ValueError):
                        self._ingest_steer(params)
            return None
        rid = message["id"]
        method = message.get("method")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return _error(rid, -32602, "params must be an object")
        if method in ("initialize", "server/discover"):
            result: dict[str, Any] = {
                "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": self._capabilities(),
                "serverInfo": {"name": "rio", "version": current_version()},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            extra_tools = self.extensions.direct_mcp_tools() if self.extensions is not None else []
            result = {"tools": [tools.PYTHON, *extra_tools]}
        elif method == "tools/call":
            result = self._call(params)
        elif method == "tasks/get":
            task_id = params.get("taskId")
            if not isinstance(task_id, str) or not task_id:
                return _error(rid, -32602, "taskId must be a nonempty string")
            found = self.tasks.get(task_id)
            if found is None:
                return _error(rid, -32602, f"Unknown task: {task_id}")
            result = found
        elif method == "tasks/cancel":
            task_id = params.get("taskId")
            if not isinstance(task_id, str) or not task_id:
                return _error(rid, -32602, "taskId must be a nonempty string")
            if not self.tasks.cancel(task_id):
                return _error(rid, -32602, f"Unknown task: {task_id}")
            result = {"resultType": "complete"}
        elif method == "tasks/update":
            task_id = params.get("taskId")
            if not isinstance(task_id, str) or not self.tasks.is_input_required(task_id):
                return _error(rid, -32602, "Task is not waiting for input")
            result = {"resultType": "complete"}
        elif method == "skills/list":
            cursor = params.get("cursor")
            result = self.skills.list_skills(cursor=cursor if isinstance(cursor, str) else None)
        elif method == "skills/get":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                return _error(rid, -32602, "uri must be a nonempty string")
            skill = self.skills.get_skill(uri)
            if skill is None:
                return _error(rid, -32602, f"Unknown skill: {uri}")
            result = skill
        elif method == "resources/list":
            result = {"resources": self.skills.list_resources()}
        elif method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
                return _error(rid, -32602, "uri must be a nonempty string")
            resource = self.skills.read_resource(uri)
            if resource is None:
                return _error(rid, -32602, f"Unknown resource: {uri}")
            result = resource
        elif method == "resources/directory/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri:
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
            kept.append(event.model_copy(update={"body": processed.body}))
        return kept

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

    def _run_tool(self, name: Any, args: Any) -> dict[str, Any]:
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
            text = f"unknown tool {name}"
            self._emit(
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": tool_call_id,
                    "title": str(name),
                    "kind": "other",
                    "status": "in_progress",
                }
            )
            self._emit(
                {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": tool_call_id,
                    "status": "failed",
                    "content": [{"type": "content", "content": {"type": "text", "text": text}}],
                    "rawOutput": {"text": text, "isError": True},
                }
            )
            return {"content": [{"type": "text", "text": text}], "isError": True}
        with self._call_lock:
            self.calls += 1
            call_num = self.calls
            self.out.mkdir(parents=True, exist_ok=True)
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
                mcp_client=self.mcp_client,
                cmd_manager=self.cmd_manager,
                inbox=self.inbox,
                extensions=self.extensions,
                ext_ctx=self.ext_ctx,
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

    def _call(self, params: dict[str, Any]) -> dict[str, Any]:
        name, args = params.get("name"), params.get("arguments") or {}
        if client_supports_tasks(params) and (self.async_tasks or bool(params.get("task"))):
            raw_task = params.get("task")
            task_opts: dict[str, Any] = raw_task if isinstance(raw_task, dict) else {}
            raw_ttl = task_opts.get("ttlMs", 300_000)
            ttl_ms = raw_ttl if isinstance(raw_ttl, int) or raw_ttl is None else 300_000
            return self.tasks.create(
                lambda _cancel: self._run_tool(name, args),
                ttl_ms=ttl_ms,
            )
        return self._run_tool(name, args)

    def close(self) -> None:
        """Shut down extensions, stop active tasks, kill jobs, and close MCP clients and inbox."""
        if self.extensions is not None and self.ext_ctx is not None:
            self.extensions.dispatch_session_shutdown(
                SessionShutdownEvent(cwd=self.cwd.resolve(), run_id=self.inbox.run_id),
                self.ext_ctx,
            )
        self.tasks.close()
        self.cmd_manager.close()
        self.mcp_client.close()
        self.inbox.close()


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
