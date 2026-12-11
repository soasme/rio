"""Extension loader, scoped ``ExtensionAPI``, and deterministic event runtime."""

from __future__ import annotations

import contextvars
import copy
import hashlib
import importlib.machinery
import importlib.util
import logging
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, Self, TypeVar

from rio._util import config_dir, load_user_config
from rio.extensions.types import (
    API_VERSION,
    MAX_CONTINUATIONS,
    MAX_NESTED_TOOL_DEPTH,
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
    CliUiProvider,
    CommandDefinition,
    EntryRecord,
    EventBus,
    EventName,
    ExecutionBackend,
    ExtensionBlockedError,
    ExtensionContext,
    ExtensionError,
    ExtensionInfo,
    FinalOutputEvent,
    FinalOutputResult,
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

if TYPE_CHECKING:
    from rio.agents import Run

log = logging.getLogger(__name__)
_CURRENT_CONTEXT: contextvars.ContextVar[ExtensionContext | None] = contextvars.ContextVar(
    "rio_ext_context", default=None
)
_TOOL_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar("rio_ext_tool_depth", default=0)


class _FromDict(Protocol):
    @classmethod
    def from_dict(cls, data: Any) -> Self: ...


class _GuardResult(_FromDict, Protocol):
    block: bool
    reason: str


SetupFn = Callable[["ExtensionAPI"], None]
EventHandler = Callable[[Any, ExtensionContext], Any]
_EventT = TypeVar(
    "_EventT",
    BeforeRunEvent,
    FinalOutputEvent,
    BeforePythonEvent,
    AfterPythonEvent,
    BeforeCmdEvent,
    BeforeMcpEvent,
    AfterMcpEvent,
)
_ResultT = TypeVar("_ResultT", bound=_FromDict)
_GuardResultT = TypeVar("_GuardResultT", bound=_GuardResult)


def _installed_module(name: str) -> Path | None:
    """Find an installed top-level module ``name``; never from the current directory."""
    if not name.isidentifier():
        return None
    cwd = Path.cwd().resolve()
    search = [p for p in sys.path if p and Path(p).resolve() != cwd]
    spec = importlib.machinery.PathFinder.find_spec(name, search)
    if spec is None or spec.origin is None or not spec.origin.endswith(".py"):
        return None
    return Path(spec.origin)


def _resolve_ext_entry(path: Path, module: str | None = None) -> Path:
    """Resolve an extension file, package directory, or installed module name."""
    resolved = path.expanduser().resolve()
    if not resolved.exists():
        installed = _installed_module(module if module is not None else str(path))
        if installed is not None:
            return installed
    if resolved.is_dir():
        init_file = resolved / "__init__.py"
        if init_file.is_file():
            return init_file
        raise ExtensionError(f"Extension directory missing __init__.py: {resolved}")
    if resolved.is_file():
        return resolved
    raise ExtensionError(f"Extension path or installed module does not exist: {resolved}")


def discover_extension_paths(
    home: Path | None = None,
    *,
    extra: Sequence[Path] = (),
    include_config: bool = True,
) -> list[Path]:
    """Discover user-owned extensions from ``extensions/`` and ``config.json`` in the config dir,
    and explicit ``--extension`` paths. Never auto-loads from a repository ``cwd``.
    """
    rio_home = home or config_dir()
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
        raw = load_user_config(rio_home)
        if isinstance(raw.get("extensions"), list):
            for item in raw["extensions"]:
                if isinstance(item, str) and item.strip():
                    candidate = Path(item.strip()).expanduser()
                    if not candidate.is_absolute():
                        candidate = rio_home / candidate
                    _add(_resolve_ext_entry(candidate, module=item.strip()))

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
        """Register a custom tool (``codemode`` under ``/mnt/ext/``, ``direct``, or ``hidden``)."""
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
        """Mount a custom virtual namespace under ``/mnt/<namespace>/``."""
        provider = VfsProvider(
            namespace=namespace,
            description=description,
            read=read,
            write=write,
            extension=self._name,
        )
        self._runtime._register_vfs(self._name, provider)

    def register_backend(self, backend: ExecutionBackend) -> None:
        """Register a pluggable OAFS execution backend (cmd, workspace, net, env)."""
        self._runtime._register_backend(self._name, backend)

    def register_ui(self, ui: CliUiProvider) -> None:
        """Register a custom human-mode CLI UI replacing Rio's default progress & output."""
        self._runtime._register_ui(self._name, ui)

    def register_mcp_server(self, name: str, config: McpServerConfig | dict[str, Any]) -> None:
        """Programmatically register an external MCP server for this session."""
        parsed = (
            config
            if isinstance(config, McpServerConfig)
            else McpServerConfig.from_dict({**config, "literal": True})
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
        self._backend: ExecutionBackend | None = None
        self._backend_closed = False
        self._ui: CliUiProvider | None = None
        self._replaceable: set[str] = set()
        self._active_context: ExtensionContext | None = None
        self._shutdown_done = False

    def _can_replace(self, owner: str, new_ext: str) -> bool:
        return owner == new_ext or (owner in self._replaceable and new_ext not in self._replaceable)

    def _unload_extension(self, name: str) -> None:
        self._loaded = [info for info in self._loaded if info.name != name]
        self._replaceable.discard(name)
        for event, items in list(self._handlers.items()):
            self._handlers[event] = [(ext, h) for ext, h in items if ext != name]
        self._tools = {k: v for k, v in self._tools.items() if v.extension != name}
        self._vfs = {k: v for k, v in self._vfs.items() if v.extension != name}
        self._mcp_servers = {k: v for k, v in self._mcp_servers.items() if v[0] != name}
        self._commands = {k: v for k, v in self._commands.items() if v.extension != name}
        self._flags = {k: v for k, v in self._flags.items() if v.extension != name}
        if self._backend is not None and self._backend.extension == name:
            self._backend = None
        if self._ui is not None and self._ui.extension == name:
            self._ui = None

    @property
    def active_context(self) -> ExtensionContext | None:
        return _CURRENT_CONTEXT.get() or self._active_context

    def loaded_extensions(self) -> list[ExtensionInfo]:
        with self._lock:
            return list(self._loaded)

    def load_setup(
        self,
        name: str,
        setup_fn: SetupFn,
        *,
        source: str = "<memory>",
        replaceable: bool = False,
    ) -> None:
        """Register an in-memory extension factory ``setup(rio)``."""
        if not valid_name(name):
            raise ExtensionError(f"Invalid extension name: {name!r}")
        with self._lock:
            existing = next((info for info in self._loaded if info.name == name), None)
            if existing is not None:
                if existing.replaceable and not replaceable:
                    self._unload_extension(name)
                elif replaceable:
                    return
                else:
                    raise ExtensionError(f"Extension {name!r} is already loaded")
            if replaceable:
                self._replaceable.add(name)
        api = ExtensionAPI(self, name)
        try:
            setup_fn(api)
        except Exception:
            with self._lock:
                self._unload_extension(name)
            raise
        with self._lock:
            self._loaded.append(
                ExtensionInfo(
                    name=name,
                    source=source,
                    api_version=API_VERSION,
                    replaceable=replaceable,
                )
            )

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
            if existing is not None and not self._can_replace(existing.extension, extension):
                raise ExtensionError(
                    f"Tool {tool.name!r} is already registered by extension {existing.extension!r}"
                )
            self._tools[tool.name] = replace(tool, extension=extension)

    def set_tool_exposure(self, name: str, exposure: ToolExposure) -> None:
        with self._lock:
            tool = self._tools.get(name)
            if tool is not None:
                self._tools[name] = replace(tool, exposure=exposure)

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
        depth = _TOOL_DEPTH.get()
        if depth >= MAX_NESTED_TOOL_DEPTH:
            raise ExtensionError(
                f"Nested extension tool call depth exceeded ({MAX_NESTED_TOOL_DEPTH})"
            )
        token = _TOOL_DEPTH.set(depth + 1)
        try:
            return tool.execute(args, ctx)
        finally:
            _TOOL_DEPTH.reset(token)

    def _register_vfs(self, extension: str, provider: VfsProvider) -> None:
        ns = provider.namespace
        if not valid_name(ns):
            raise ExtensionError(f"Invalid VFS namespace: {ns!r}")
        if ns in RESERVED_VFS_NAMESPACES:
            raise ExtensionError(f"Cannot override reserved OAFS namespace: {ns!r}")
        with self._lock:
            existing = self._vfs.get(ns)
            if existing is not None and not self._can_replace(existing.extension, extension):
                raise ExtensionError(
                    f"VFS namespace /mnt/{ns}/ is already registered by {existing.extension!r}"
                )
            self._vfs[ns] = provider

    def _register_backend(self, extension: str, backend: ExecutionBackend) -> None:
        with self._lock:
            existing = self._backend
            if existing is not None and not self._can_replace(existing.extension, extension):
                raise ExtensionError(
                    f"Execution backend is already registered by extension {existing.extension!r}"
                )
            self._backend = replace(backend, extension=extension)
            self._backend_closed = False

    def backend(self) -> ExecutionBackend | None:
        with self._lock:
            return self._backend

    def _register_ui(self, extension: str, ui: CliUiProvider) -> None:
        with self._lock:
            existing = self._ui
            if existing is not None and not self._can_replace(existing.extension, extension):
                raise ExtensionError(
                    f"CLI UI is already registered by extension {existing.extension!r}"
                )
            self._ui = replace(ui, extension=extension)

    def ui_provider(self) -> CliUiProvider | None:
        with self._lock:
            return self._ui

    def close_backend(self) -> None:
        with self._lock:
            if self._backend_closed or self._backend is None:
                return
            self._backend_closed = True
            backend = self._backend
        if backend.net is not None and backend.net.close is not None:
            try:
                backend.net.close()
            except Exception:
                log.debug("Backend net.close() failed", exc_info=True)
        if backend.close is not None:
            try:
                backend.close()
            except Exception:
                log.debug("Backend close() failed", exc_info=True)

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
            if existing is not None and not self._can_replace(existing[0], extension):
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
            if existing is not None and not self._can_replace(existing.extension, extension):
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
            if existing is not None and not self._can_replace(existing.extension, extension):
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
                flag = self._flags.get(key)
                if flag is None:
                    continue
                if (flag.flag_type == "bool" and isinstance(value, bool)) or (
                    flag.flag_type == "str" and isinstance(value, str)
                ):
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

    def _dispatch_notify(self, name: EventName, event: Any, ctx: ExtensionContext) -> None:
        tok = _CURRENT_CONTEXT.set(ctx)
        try:
            for ext_name, handler in self._handlers_for(name):
                try:
                    handler(event, ctx)
                except Exception:
                    log.debug("Extension %r %s handler failed", ext_name, name, exc_info=True)
        finally:
            _CURRENT_CONTEXT.reset(tok)

    def _dispatch_guard(
        self,
        name: EventName,
        event: _EventT,
        ctx: ExtensionContext,
        result_cls: type[_GuardResultT],
        apply: Callable[[_EventT, _GuardResultT], dict[str, Any]],
    ) -> _EventT:
        current = copy.deepcopy(event)
        tok = _CURRENT_CONTEXT.set(ctx)
        try:
            for ext_name, handler in self._handlers_for(name):
                try:
                    res = handler(current, ctx)
                    if res is None:
                        continue
                    parsed = res if isinstance(res, result_cls) else result_cls.from_dict(res)
                    if parsed.block:
                        reason = parsed.reason or f"blocked by extension {ext_name!r}"
                        raise ExtensionBlockedError(f"Extension {name} blocked: {reason}")
                    updates = apply(current, parsed)
                    if updates:
                        current = replace(current, **updates)
                except ExtensionBlockedError:
                    raise
                except Exception as exc:
                    raise ExtensionBlockedError(
                        f"Extension {ext_name!r} {name} failed: {exc}"
                    ) from None
            return current
        finally:
            _CURRENT_CONTEXT.reset(tok)

    def _dispatch_transform(
        self,
        name: EventName,
        event: _EventT,
        ctx: ExtensionContext,
        result_cls: type[_ResultT],
        apply: Callable[[_EventT, _ResultT], dict[str, Any]],
    ) -> _EventT:
        current = copy.deepcopy(event)
        tok = _CURRENT_CONTEXT.set(ctx)
        try:
            for ext_name, handler in self._handlers_for(name):
                try:
                    res = handler(current, ctx)
                    if res is None:
                        continue
                    parsed = res if isinstance(res, result_cls) else result_cls.from_dict(res)
                    updates = apply(current, parsed)
                    if updates:
                        current = replace(current, **updates)
                except Exception:
                    log.debug("Extension %r %s handler failed", ext_name, name, exc_info=True)
                    continue
            return current
        finally:
            _CURRENT_CONTEXT.reset(tok)

    def prepare_run(
        self,
        run: Run,
        *,
        agent: str,
        run_id: str,
        iteration: int,
        ctx: ExtensionContext,
    ) -> Run:
        """Apply ``before_run`` guards/mutations and emit ``run_start``."""
        checked = self.dispatch_before_run(
            BeforeRunEvent(
                task=run.task,
                agent=agent,
                model=run.model,
                cwd=run.cwd,
                system_prompt=run.system,
                env={},
                iteration=iteration,
            ),
            ctx,
        )
        run = replace(
            run,
            task=checked.task,
            system_override=checked.system_prompt,
            extra_env=checked.env,
        )
        self.dispatch_run_start(
            RunStartEvent(
                task=run.task,
                agent=agent,
                model=run.model,
                cwd=run.cwd,
                run_id=run_id,
                iteration=iteration,
            ),
            ctx,
        )
        return run

    def finish_run(
        self,
        run: Run,
        *,
        agent: str,
        run_id: str,
        returncode: int,
        cancelled: bool,
        iteration: int,
        ctx: ExtensionContext,
    ) -> str | None:
        """Emit ``run_end`` and return any continuation task."""
        return self.dispatch_run_end(
            RunEndEvent(
                task=run.task,
                agent=agent,
                model=run.model,
                cwd=run.cwd,
                run_id=run_id,
                returncode=returncode,
                cancelled=cancelled,
                iteration=iteration,
            ),
            ctx,
        )

    def dispatch_before_run(self, event: BeforeRunEvent, ctx: ExtensionContext) -> BeforeRunEvent:
        def _apply(cur: BeforeRunEvent, parsed: BeforeRunResult) -> dict[str, Any]:
            updates: dict[str, Any] = {}
            if parsed.task is not None:
                updates["task"] = parsed.task
            if parsed.system_prompt is not None:
                updates["system_prompt"] = parsed.system_prompt
            elif parsed.append_system:
                updates["system_prompt"] = f"{cur.system_prompt.rstrip()}\n\n{parsed.append_system}"
            if parsed.env:
                updates["env"] = {**cur.env, **parsed.env}
            return updates

        return self._dispatch_guard("before_run", event, ctx, BeforeRunResult, _apply)

    def dispatch_run_start(self, event: RunStartEvent, ctx: ExtensionContext) -> None:
        self._dispatch_notify("run_start", event, ctx)

    def dispatch_run_end(
        self,
        event: RunEndEvent,
        ctx: ExtensionContext,
        *,
        max_continuations: int = MAX_CONTINUATIONS,
    ) -> str | None:
        continuation: str | None = None
        tok = _CURRENT_CONTEXT.set(ctx)
        try:
            for ext_name, handler in self._handlers_for("run_end"):
                try:
                    res = handler(event, ctx)
                    if res is None:
                        continue
                    parsed = res if isinstance(res, RunEndResult) else RunEndResult.from_dict(res)
                except Exception:
                    log.debug("Extension %r run_end handler failed", ext_name, exc_info=True)
                    continue
                if (
                    parsed.continue_task
                    and continuation is None
                    and not event.cancelled
                    and event.iteration < max_continuations
                ):
                    continuation = parsed.continue_task
            return continuation
        finally:
            _CURRENT_CONTEXT.reset(tok)

    def dispatch_final_output(
        self, event: FinalOutputEvent, ctx: ExtensionContext
    ) -> FinalOutputEvent:
        return self._dispatch_transform(
            "final_output",
            event,
            ctx,
            FinalOutputResult,
            lambda _cur, p: {
                k: v for k, v in (("text", p.text), ("status_bar", p.status_bar)) if v is not None
            },
        )

    def dispatch_session_start(self, event: SessionStartEvent, ctx: ExtensionContext) -> None:
        self._active_context = ctx
        self._dispatch_notify("session_start", event, ctx)

    def dispatch_session_shutdown(self, event: SessionShutdownEvent, ctx: ExtensionContext) -> None:
        with self._lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self._dispatch_notify("session_shutdown", event, ctx)
        self._active_context = None

    def dispatch_before_python(
        self, event: BeforePythonEvent, ctx: ExtensionContext
    ) -> BeforePythonEvent:
        return self._dispatch_guard(
            "before_python",
            event,
            ctx,
            BeforePythonResult,
            lambda _cur, p: {
                k: v for k, v in (("code", p.code), ("timeout_s", p.timeout_s)) if v is not None
            },
        )

    def dispatch_after_python(
        self, event: AfterPythonEvent, ctx: ExtensionContext
    ) -> AfterPythonEvent:
        return self._dispatch_transform(
            "after_python",
            event,
            ctx,
            AfterPythonResult,
            lambda _cur, p: {
                k: v for k, v in (("output", p.output), ("is_error", p.is_error)) if v is not None
            },
        )

    def dispatch_before_cmd(self, event: BeforeCmdEvent, ctx: ExtensionContext) -> BeforeCmdEvent:
        return self._dispatch_guard(
            "before_cmd",
            event,
            ctx,
            BeforeCmdResult,
            lambda _cur, p: {
                k: v
                for k, v in (("command", p.command), ("timeout_s", p.timeout_s))
                if v is not None
            },
        )

    def dispatch_after_cmd(self, event: AfterCmdEvent, ctx: ExtensionContext) -> None:
        self._dispatch_notify("after_cmd", event, ctx)

    def dispatch_before_mcp(self, event: BeforeMcpEvent, ctx: ExtensionContext) -> BeforeMcpEvent:
        return self._dispatch_guard(
            "before_mcp",
            event,
            ctx,
            BeforeMcpResult,
            lambda _cur, p: {"arguments": p.arguments} if p.arguments is not None else {},
        )

    def dispatch_after_mcp(self, event: AfterMcpEvent, ctx: ExtensionContext) -> AfterMcpEvent:
        def _apply(_cur: AfterMcpEvent, p: AfterMcpResult) -> dict[str, Any]:
            updates: dict[str, Any] = {}
            if p.replace_result:
                updates["result"] = p.result
            if p.is_error is not None:
                updates["is_error"] = p.is_error
            return updates

        return self._dispatch_transform("after_mcp", event, ctx, AfterMcpResult, _apply)

    def dispatch_inbox_event(
        self, event: InboxHookEvent, ctx: ExtensionContext
    ) -> InboxHookEvent | None:
        current = copy.deepcopy(event)
        tok = _CURRENT_CONTEXT.set(ctx)
        try:
            for ext_name, handler in self._handlers_for("inbox_event"):
                try:
                    res = handler(current, ctx)
                    if res is None:
                        continue
                    parsed = (
                        res if isinstance(res, InboxHookResult) else InboxHookResult.from_dict(res)
                    )
                except Exception:
                    log.debug("Extension %r inbox_event handler failed", ext_name, exc_info=True)
                    continue
                if parsed.suppress:
                    return None
                if parsed.body is not None:
                    current = replace(current, body=parsed.body)
            return current
        finally:
            _CURRENT_CONTEXT.reset(tok)
