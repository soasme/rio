"""Extension loader, scoped ``ExtensionAPI``, and deterministic event runtime."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from rio.extensions.types import (
    API_VERSION,
    MAX_CONTINUATIONS,
    RESERVED_VFS_NAMESPACES,
    VALID_EVENTS,
    AfterCmdEvent,
    AfterMcpEvent,
    AfterMcpResult,
    AfterPythonEvent,
    AfterPythonResult,
    BeforeCmdEvent,
    BeforeCmdResult,
    BeforeMcpEvent,
    BeforeMcpResult,
    BeforePythonEvent,
    BeforePythonResult,
    BeforeRunEvent,
    BeforeRunResult,
    CommandDefinition,
    EntryRecord,
    EventBus,
    EventName,
    ExtensionBlockedError,
    ExtensionContext,
    ExtensionError,
    ExtensionInfo,
    FlagDefinition,
    FlagType,
    InboxHookEvent,
    InboxHookResult,
    RunEndEvent,
    RunEndResult,
    RunStartEvent,
    SessionShutdownEvent,
    SessionStartEvent,
    ToolDefinition,
    ToolExposure,
    ToolInfo,
    VfsProvider,
    valid_name,
)
from rio.mcp_client import McpServerConfig, valid_server_name

SetupFn = Callable[["ExtensionAPI"], None]
EventHandler = Callable[[Any, ExtensionContext], Any]


def _resolve_ext_entry(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.is_dir():
        init_file = resolved / "__init__.py"
        if init_file.is_file():
            return init_file
        raise ExtensionError(f"Extension directory missing __init__.py: {resolved}")
    if resolved.is_file():
        return resolved
    raise ExtensionError(f"Extension path does not exist: {resolved}")


def discover_extension_paths(
    home: Path | None = None,
    *,
    extra: Sequence[Path] = (),
    include_config: bool = True,
) -> list[Path]:
    """Discover user-owned extensions from ``~/.rio/extensions/``, ``~/.rio/config.json``,
    and explicit ``--extension`` paths. Never auto-loads from a repository ``cwd``.
    """
    rio_home = home or (Path.home() / ".rio")
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(entry: Path) -> None:
        if entry not in seen:
            seen.add(entry)
            found.append(entry)

    ext_dir = rio_home / "extensions"
    if ext_dir.is_dir():
        for child in sorted(ext_dir.iterdir(), key=lambda p: p.name):
            if child.name.startswith("_") or child.name.startswith("."):
                continue
            if child.is_file() and child.suffix == ".py":
                _add(child.resolve())
            elif child.is_dir() and (child / "__init__.py").is_file():
                _add((child / "__init__.py").resolve())

    if include_config:
        cfg_path = rio_home / "config.json"
        if cfg_path.is_file():
            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict) and isinstance(raw.get("extensions"), list):
                for item in raw["extensions"]:
                    if isinstance(item, str) and item.strip():
                        _add(_resolve_ext_entry(Path(item.strip())))

    for explicit in extra:
        _add(_resolve_ext_entry(explicit))

    return found


class ExtensionAPI:
    """Scoped registration handle passed to an extension's ``setup(rio)`` function."""

    def __init__(self, runtime: ExtensionRuntime, extension_name: str) -> None:
        self._runtime = runtime
        self._name = extension_name

    @property
    def api_version(self) -> int:
        return API_VERSION

    @property
    def extension_name(self) -> str:
        return self._name

    @property
    def events(self) -> EventBus:
        return self._runtime.events

    def on(self, event: EventName, handler: EventHandler) -> Callable[[], None]:
        """Subscribe ``handler(event, ctx)`` to a lifecycle event; returns unsubscribe."""
        return self._runtime._register_handler(event, self._name, handler)

    def register_tool(self, tool: ToolDefinition) -> None:
        """Register a custom tool (``codemode`` under ``/rio/ext/``, ``direct``, or ``hidden``)."""
        self._runtime._register_tool(self._name, tool)

    def set_tool_exposure(self, name: str, exposure: ToolExposure) -> None:
        """Dynamically change a registered tool's exposure."""
        self._runtime.set_tool_exposure(name, exposure)

    def get_tools(self) -> list[ToolInfo]:
        return self._runtime.list_tools()

    def register_vfs(
        self,
        namespace: str,
        *,
        description: str,
        read: Callable[[list[str], bool, ExtensionContext], str],
        write: Callable[[list[str], str, ExtensionContext], str] | None = None,
    ) -> None:
        """Mount a custom virtual namespace under ``/rio/<namespace>/``."""
        provider = VfsProvider(
            namespace=namespace,
            description=description,
            read=read,
            write=write,
            extension=self._name,
        )
        self._runtime._register_vfs(self._name, provider)

    def register_mcp_server(self, name: str, config: McpServerConfig | dict[str, Any]) -> None:
        """Programmatically register an external MCP server for this session."""
        parsed = (
            config
            if isinstance(config, McpServerConfig)
            else McpServerConfig.model_validate({**config, "literal": True})
        )
        if bool(parsed.command) == bool(parsed.url):
            raise ExtensionError(f"MCP server {name!r} must specify exactly one of command or url")
        self._runtime._register_mcp_server(self._name, name, parsed)

    def unregister_mcp_server(self, name: str) -> None:
        """Remove an external MCP server registered by this extension."""
        self._runtime._unregister_mcp_server(self._name, name)

    def register_command(
        self,
        name: str,
        handler: Callable[[list[str], ExtensionContext], int | None],
        *,
        description: str = "",
    ) -> None:
        """Register a custom workflow command invoked via ``rio ext run <name>``."""
        cmd = CommandDefinition(
            name=name,
            description=description,
            handler=handler,
            extension=self._name,
        )
        self._runtime._register_command(self._name, cmd)

    def register_flag(
        self,
        name: str,
        *,
        flag_type: FlagType = "bool",
        default: bool | str = False,
        description: str = "",
    ) -> None:
        """Register a custom CLI flag parsed on ``rio run`` and ``rio ext run``."""
        flag = FlagDefinition(
            name=name,
            flag_type=flag_type,
            default=default,
            description=description,
            extension=self._name,
        )
        self._runtime._register_flag(self._name, flag)

    def get_flag(self, name: str) -> bool | str | None:
        return self._runtime.get_flag(name)

    def append_entry(
        self, custom_type: str, data: dict[str, Any] | None = None
    ) -> EntryRecord | None:
        """Persist a durable entry if a runtime context is currently bound."""
        ctx = self._runtime.active_context
        if ctx is None:
            return None
        return ctx.append_entry(custom_type, data, extension=self._name)


class ExtensionRuntime:
    """Host runtime owning loaded extensions, capabilities, and ordered event dispatch."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.events = EventBus()
        self._loaded: list[ExtensionInfo] = []
        self._handlers: dict[str, list[tuple[str, EventHandler]]] = {}
        self._tools: dict[str, ToolDefinition] = {}
        self._vfs: dict[str, VfsProvider] = {}
        self._mcp_servers: dict[str, tuple[str, McpServerConfig]] = {}
        self._commands: dict[str, CommandDefinition] = {}
        self._flags: dict[str, FlagDefinition] = {}
        self._flag_values: dict[str, bool | str] = {}
        self._active_context: ExtensionContext | None = None
        self._shutdown_done = False

    @property
    def active_context(self) -> ExtensionContext | None:
        return self._active_context

    def bind_context(self, ctx: ExtensionContext | None) -> None:
        self._active_context = ctx

    def loaded_extensions(self) -> list[ExtensionInfo]:
        with self._lock:
            return list(self._loaded)

    def load_setup(self, name: str, setup_fn: SetupFn, *, source: str = "<memory>") -> None:
        """Register an in-memory extension factory ``setup(rio)``."""
        if not valid_name(name):
            raise ExtensionError(f"Invalid extension name: {name!r}")
        api = ExtensionAPI(self, name)
        setup_fn(api)
        with self._lock:
            self._loaded.append(ExtensionInfo(name=name, source=source, api_version=API_VERSION))

    def load_path(self, path: Path) -> None:
        """Import one Python extension file and call its ``setup(rio)`` entrypoint."""
        entry = _resolve_ext_entry(path)
        ext_name = entry.parent.name if entry.name == "__init__.py" else entry.stem
        if not valid_name(ext_name):
            raise ExtensionError(f"Invalid extension name derived from {entry}: {ext_name!r}")
        digest = hashlib.sha256(str(entry).encode("utf-8")).hexdigest()[:12]
        module_name = f"_rio_ext_{ext_name.replace('-', '_').replace('.', '_')}_{digest}"
        spec = importlib.util.spec_from_file_location(module_name, entry)
        if spec is None or spec.loader is None:
            raise ExtensionError(f"Cannot load extension module: {entry}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            sys.modules.pop(module_name, None)
            raise ExtensionError(f"Extension {ext_name!r} failed during import: {exc}") from exc
        declared_api = getattr(module, "EXTENSION_API_VERSION", API_VERSION)
        if declared_api != API_VERSION:
            raise ExtensionError(
                f"Extension {ext_name!r} requires API version {declared_api} "
                f"(Rio provides {API_VERSION})"
            )
        setup_fn = getattr(module, "setup", None)
        if not callable(setup_fn):
            raise ExtensionError(
                f"Extension {ext_name!r} ({entry}) must define callable setup(rio)"
            )
        self.load_setup(ext_name, setup_fn, source=str(entry))

    def load_paths(self, paths: Sequence[Path]) -> None:
        for path in paths:
            self.load_path(path)

    # -------------------------------------------------------------------------
    # Registration internals
    # -------------------------------------------------------------------------

    def _register_handler(
        self, event: EventName, extension: str, handler: EventHandler
    ) -> Callable[[], None]:
        if event not in VALID_EVENTS:
            raise ExtensionError(f"Unknown lifecycle event: {event!r}")
        pair = (extension, handler)
        with self._lock:
            self._handlers.setdefault(event, []).append(pair)

        def _unsubscribe() -> None:
            with self._lock:
                items = self._handlers.get(event)
                if items and pair in items:
                    items.remove(pair)

        return _unsubscribe

    def _register_tool(self, extension: str, tool: ToolDefinition) -> None:
        if not valid_name(tool.name):
            raise ExtensionError(f"Invalid tool name: {tool.name!r}")
        if tool.name == "python":
            raise ExtensionError("Cannot override core tool 'python'")
        with self._lock:
            existing = self._tools.get(tool.name)
            if existing is not None and existing.extension != extension:
                raise ExtensionError(
                    f"Tool {tool.name!r} is already registered by extension {existing.extension!r}"
                )
            self._tools[tool.name] = tool.model_copy(update={"extension": extension})

    def set_tool_exposure(self, name: str, exposure: ToolExposure) -> None:
        with self._lock:
            tool = self._tools.get(name)
            if tool is not None:
                self._tools[name] = tool.model_copy(update={"exposure": exposure})

    def list_tools(self) -> list[ToolInfo]:
        with self._lock:
            return [self._tools[name].info() for name in sorted(self._tools)]

    def direct_mcp_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                self._tools[name].to_mcp_tool()
                for name in sorted(self._tools)
                if self._tools[name].exposure == "direct"
            ]

    def codemode_tools(self) -> list[ToolInfo]:
        with self._lock:
            return [
                self._tools[name].info()
                for name in sorted(self._tools)
                if self._tools[name].exposure in ("codemode", "direct")
            ]

    def get_tool(self, name: str) -> ToolDefinition | None:
        with self._lock:
            return self._tools.get(name)

    def execute_tool(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ExtensionContext,
        *,
        direct_only: bool = False,
    ) -> Any:
        tool = self.get_tool(name)
        if tool is None or tool.exposure == "hidden":
            raise KeyError(f"Unknown extension tool: {name}")
        if direct_only and tool.exposure != "direct":
            raise KeyError(f"Tool {name!r} is not exposed directly")
        return tool.execute(args, ctx)

    def _register_vfs(self, extension: str, provider: VfsProvider) -> None:
        ns = provider.namespace
        if not valid_name(ns):
            raise ExtensionError(f"Invalid VFS namespace: {ns!r}")
        if ns in RESERVED_VFS_NAMESPACES:
            raise ExtensionError(f"Cannot override reserved /rio/{ns}/ namespace")
        with self._lock:
            existing = self._vfs.get(ns)
            if existing is not None and existing.extension != extension:
                raise ExtensionError(
                    f"VFS namespace /rio/{ns}/ is already registered by {existing.extension!r}"
                )
            self._vfs[ns] = provider

    def vfs_mounts(self) -> list[VfsProvider]:
        with self._lock:
            return [self._vfs[ns] for ns in sorted(self._vfs)]

    def get_vfs(self, namespace: str) -> VfsProvider | None:
        with self._lock:
            return self._vfs.get(namespace)

    def _register_mcp_server(self, extension: str, name: str, config: McpServerConfig) -> None:
        if not valid_server_name(name):
            raise ExtensionError(f"Invalid MCP server name: {name!r}")
        with self._lock:
            existing = self._mcp_servers.get(name)
            if existing is not None and existing[0] != extension:
                raise ExtensionError(
                    f"MCP server {name!r} is already registered by {existing[0]!r}"
                )
            self._mcp_servers[name] = (extension, config)

    def _unregister_mcp_server(self, extension: str, name: str) -> None:
        with self._lock:
            existing = self._mcp_servers.get(name)
            if existing is not None and existing[0] == extension:
                del self._mcp_servers[name]

    def mcp_servers(self) -> dict[str, McpServerConfig]:
        with self._lock:
            return {name: cfg for name, (_ext, cfg) in self._mcp_servers.items()}

    def _register_command(self, extension: str, cmd: CommandDefinition) -> None:
        if not valid_name(cmd.name):
            raise ExtensionError(f"Invalid command name: {cmd.name!r}")
        with self._lock:
            existing = self._commands.get(cmd.name)
            if existing is not None and existing.extension != extension:
                raise ExtensionError(
                    f"Command {cmd.name!r} is already registered by {existing.extension!r}"
                )
            self._commands[cmd.name] = cmd

    def commands(self) -> list[CommandDefinition]:
        with self._lock:
            return [self._commands[name] for name in sorted(self._commands)]

    def run_command(self, name: str, argv: list[str], ctx: ExtensionContext) -> int:
        with self._lock:
            cmd = self._commands.get(name)
        if cmd is None:
            raise ExtensionError(f"Unknown extension command: {name!r}")
        previous = self._active_context
        self._active_context = ctx
        try:
            code = cmd.handler(argv, ctx)
            return int(code) if isinstance(code, int) and not isinstance(code, bool) else 0
        finally:
            self._active_context = previous

    def _register_flag(self, extension: str, flag: FlagDefinition) -> None:
        if not valid_name(flag.name):
            raise ExtensionError(f"Invalid flag name: {flag.name!r}")
        with self._lock:
            existing = self._flags.get(flag.name)
            if existing is not None and existing.extension != extension:
                raise ExtensionError(
                    f"Flag --{flag.name} is already registered by {existing.extension!r}"
                )
            self._flags[flag.name] = flag
            self._flag_values.setdefault(flag.name, flag.default)

    def flags(self) -> list[FlagDefinition]:
        with self._lock:
            return [self._flags[name] for name in sorted(self._flags)]

    def set_flag_values(self, values: dict[str, bool | str]) -> None:
        with self._lock:
            for key, value in values.items():
                if key in self._flags:
                    self._flag_values[key] = value

    def get_flag(self, name: str) -> bool | str | None:
        with self._lock:
            if name in self._flag_values:
                return self._flag_values[name]
            flag = self._flags.get(name)
            return flag.default if flag is not None else None

    # -------------------------------------------------------------------------
    # Event Dispatch (deterministic order; guards fail-closed)
    # -------------------------------------------------------------------------

    def _handlers_for(self, event: EventName) -> list[tuple[str, EventHandler]]:
        with self._lock:
            return list(self._handlers.get(event, ()))

    def dispatch_before_run(self, event: BeforeRunEvent, ctx: ExtensionContext) -> BeforeRunEvent:
        current = event.model_copy(deep=True)
        for ext_name, handler in self._handlers_for("before_run"):
            try:
                res = handler(current, ctx)
            except ExtensionBlockedError:
                raise
            except Exception as exc:
                raise ExtensionBlockedError(
                    f"Extension {ext_name!r} before_run failed: {exc}"
                ) from None
            if res is None:
                continue
            parsed = (
                res if isinstance(res, BeforeRunResult) else BeforeRunResult.model_validate(res)
            )
            if parsed.block:
                reason = parsed.reason or f"blocked by extension {ext_name!r}"
                raise ExtensionBlockedError(f"Extension before_run blocked: {reason}")
            updates: dict[str, Any] = {}
            if parsed.task is not None:
                updates["task"] = parsed.task
            if parsed.system_prompt is not None:
                updates["system_prompt"] = parsed.system_prompt
            elif parsed.append_system:
                base = current.system_prompt.rstrip()
                updates["system_prompt"] = f"{base}\n\n{parsed.append_system}"
            if parsed.env:
                updates["env"] = {**current.env, **parsed.env}
            if updates:
                current = current.model_copy(update=updates)
        return current

    def dispatch_run_start(self, event: RunStartEvent, ctx: ExtensionContext) -> None:
        for _ext_name, handler in self._handlers_for("run_start"):
            with suppress(Exception):
                handler(event, ctx)

    def dispatch_run_end(
        self,
        event: RunEndEvent,
        ctx: ExtensionContext,
        *,
        max_continuations: int = MAX_CONTINUATIONS,
    ) -> str | None:
        continuation: str | None = None
        for _ext_name, handler in self._handlers_for("run_end"):
            try:
                res = handler(event, ctx)
            except Exception:
                continue
            if res is None:
                continue
            parsed = res if isinstance(res, RunEndResult) else RunEndResult.model_validate(res)
            if (
                parsed.continue_task
                and continuation is None
                and not event.cancelled
                and event.iteration < max_continuations
            ):
                continuation = parsed.continue_task
        return continuation

    def dispatch_session_start(self, event: SessionStartEvent, ctx: ExtensionContext) -> None:
        self._active_context = ctx
        for _ext_name, handler in self._handlers_for("session_start"):
            with suppress(Exception):
                handler(event, ctx)

    def dispatch_session_shutdown(self, event: SessionShutdownEvent, ctx: ExtensionContext) -> None:
        with self._lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        for _ext_name, handler in self._handlers_for("session_shutdown"):
            with suppress(Exception):
                handler(event, ctx)
        self._active_context = None

    def dispatch_before_python(
        self, event: BeforePythonEvent, ctx: ExtensionContext
    ) -> BeforePythonEvent:
        current = event.model_copy(deep=True)
        for ext_name, handler in self._handlers_for("before_python"):
            try:
                res = handler(current, ctx)
            except ExtensionBlockedError:
                raise
            except Exception as exc:
                raise ExtensionBlockedError(
                    f"Extension {ext_name!r} before_python failed: {exc}"
                ) from None
            if res is None:
                continue
            parsed = (
                res
                if isinstance(res, BeforePythonResult)
                else BeforePythonResult.model_validate(res)
            )
            if parsed.block:
                reason = parsed.reason or f"blocked by extension {ext_name!r}"
                raise ExtensionBlockedError(f"Extension before_python blocked: {reason}")
            updates: dict[str, Any] = {}
            if parsed.code is not None:
                updates["code"] = parsed.code
            if parsed.timeout_s is not None:
                updates["timeout_s"] = parsed.timeout_s
            if updates:
                current = current.model_copy(update=updates)
        return current

    def dispatch_after_python(
        self, event: AfterPythonEvent, ctx: ExtensionContext
    ) -> AfterPythonEvent:
        current = event.model_copy(deep=True)
        for _ext_name, handler in self._handlers_for("after_python"):
            try:
                res = handler(current, ctx)
            except Exception:
                continue
            if res is None:
                continue
            parsed = (
                res if isinstance(res, AfterPythonResult) else AfterPythonResult.model_validate(res)
            )
            updates: dict[str, Any] = {}
            if parsed.output is not None:
                updates["output"] = parsed.output
            if parsed.is_error is not None:
                updates["is_error"] = parsed.is_error
            if updates:
                current = current.model_copy(update=updates)
        return current

    def dispatch_before_cmd(self, event: BeforeCmdEvent, ctx: ExtensionContext) -> BeforeCmdEvent:
        current = event.model_copy(deep=True)
        for ext_name, handler in self._handlers_for("before_cmd"):
            try:
                res = handler(current, ctx)
            except ExtensionBlockedError:
                raise
            except Exception as exc:
                raise ExtensionBlockedError(
                    f"Extension {ext_name!r} before_cmd failed: {exc}"
                ) from None
            if res is None:
                continue
            parsed = (
                res if isinstance(res, BeforeCmdResult) else BeforeCmdResult.model_validate(res)
            )
            if parsed.block:
                reason = parsed.reason or f"blocked by extension {ext_name!r}"
                raise ExtensionBlockedError(f"Extension before_cmd blocked: {reason}")
            updates: dict[str, Any] = {}
            if parsed.command is not None:
                updates["command"] = parsed.command
            if parsed.timeout_s is not None:
                updates["timeout_s"] = parsed.timeout_s
            if updates:
                current = current.model_copy(update=updates)
        return current

    def dispatch_after_cmd(self, event: AfterCmdEvent, ctx: ExtensionContext) -> None:
        for _ext_name, handler in self._handlers_for("after_cmd"):
            with suppress(Exception):
                handler(event, ctx)

    def dispatch_before_mcp(self, event: BeforeMcpEvent, ctx: ExtensionContext) -> BeforeMcpEvent:
        current = event.model_copy(deep=True)
        for ext_name, handler in self._handlers_for("before_mcp"):
            try:
                res = handler(current, ctx)
            except ExtensionBlockedError:
                raise
            except Exception as exc:
                raise ExtensionBlockedError(
                    f"Extension {ext_name!r} before_mcp failed: {exc}"
                ) from None
            if res is None:
                continue
            parsed = (
                res if isinstance(res, BeforeMcpResult) else BeforeMcpResult.model_validate(res)
            )
            if parsed.block:
                reason = parsed.reason or f"blocked by extension {ext_name!r}"
                raise ExtensionBlockedError(f"Extension before_mcp blocked: {reason}")
            if parsed.arguments is not None:
                current = current.model_copy(update={"arguments": parsed.arguments})
        return current

    def dispatch_after_mcp(self, event: AfterMcpEvent, ctx: ExtensionContext) -> AfterMcpEvent:
        current = event.model_copy(deep=True)
        for _ext_name, handler in self._handlers_for("after_mcp"):
            try:
                res = handler(current, ctx)
            except Exception:
                continue
            if res is None:
                continue
            parsed = res if isinstance(res, AfterMcpResult) else AfterMcpResult.model_validate(res)
            updates: dict[str, Any] = {}
            if parsed.replace_result:
                updates["result"] = parsed.result
            if parsed.is_error is not None:
                updates["is_error"] = parsed.is_error
            if updates:
                current = current.model_copy(update=updates)
        return current

    def dispatch_inbox_event(
        self, event: InboxHookEvent, ctx: ExtensionContext
    ) -> InboxHookEvent | None:
        current = event.model_copy(deep=True)
        for _ext_name, handler in self._handlers_for("inbox_event"):
            try:
                res = handler(current, ctx)
            except Exception:
                continue
            if res is None:
                continue
            parsed = (
                res if isinstance(res, InboxHookResult) else InboxHookResult.model_validate(res)
            )
            if parsed.suppress:
                return None
            if parsed.body is not None:
                current = current.model_copy(update={"body": parsed.body})
        return current
