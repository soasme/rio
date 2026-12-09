"""Rio's command-line application."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Generator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, NoReturn, get_args

from rio import acp, mcp, ninep
from rio._util import ensure_private_dir, stage_launch_files
from rio.acp_broker import emit_session_event, fetch_session_servers
from rio.agents import AGENTS, THINKING_LABELS, Launch, Run, resolve_launch, validate_agent_thinking
from rio.cli import status
from rio.extensions.runtime import ExtensionRuntime, discover_extension_paths
from rio.extensions.types import (
    AgentRunResult,
    ExtensionBlockedError,
    ExtensionContext,
    ExtensionError,
    FlagDefinition,
)
from rio.inbox import (
    EventKind,
    EventPriority,
    EventSource,
    list_active_runs,
    resolve_run_by_cwd,
    send_steering,
)
from rio.mcp_client import load_servers
from rio.snapshots import (
    SnapshotConflictError,
    SnapshotError,
    SnapshotStore,
    load_snapshots_enabled,
)
from rio.version import current_version


def _add_extension_flags(
    parser: argparse.ArgumentParser, extra_flags: Sequence[FlagDefinition]
) -> None:
    for flag in extra_flags:
        dest = f"ext_flag__{flag.name}"
        opt = f"--{flag.name}"
        help_text = flag.description or f"Extension flag ({flag.extension})."
        try:
            if flag.flag_type == "bool":
                parser.add_argument(
                    opt, dest=dest, action="store_true", default=bool(flag.default), help=help_text
                )
            else:
                default = str(flag.default) if flag.default is not False else ""
                parser.add_argument(opt, dest=dest, default=default, help=help_text)
        except argparse.ArgumentError:
            _die(ExtensionError(f"extension {flag.extension}: flag {opt} conflicts with rio"))


def _extract_extension_flags(
    args: argparse.Namespace, runtime: ExtensionRuntime
) -> dict[str, bool | str]:
    values: dict[str, bool | str] = {}
    for flag in runtime.flags():
        dest = f"ext_flag__{flag.name}"
        if hasattr(args, dest):
            values[flag.name] = getattr(args, dest)
    runtime.set_flag_values(values)
    return values


def _die(message: object, code: int = 1) -> NoReturn:
    print(f"rio: error: {message}", file=sys.stderr)
    raise SystemExit(code) from None


def _resolve_cwd(raw: Path | None) -> Path:
    cwd = (raw or Path.cwd()).resolve()
    if not cwd.is_dir():
        _die(f"Working directory does not exist: {cwd}")
    return cwd


def _add_extension_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-e",
        "--extension",
        dest="extensions",
        action="append",
        type=Path,
        default=[],
        help="Load a Rio extension file or package directory (repeatable).",
    )


def _prescan_extensions(argv: Sequence[str]) -> list[Path]:
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    _add_extension_arg(pre)
    ns, _ = pre.parse_known_args(list(argv))
    return list(ns.extensions)


def build_parser(*, extra_flags: Sequence[FlagDefinition] = ()) -> argparse.ArgumentParser:
    """Build Rio's command-line parser."""
    thinking_choices = tuple(THINKING_LABELS)
    parser = argparse.ArgumentParser(
        prog="rio",
        description="Run coding tasks with an agent CLI and Rio's Small Python codemode tool.",
    )
    commands = parser.add_subparsers(title="commands", metavar="COMMAND", required=True)

    run_parser = commands.add_parser(
        "run", help="execute a task", description="Execute a task with an agent CLI."
    )
    run_parser.add_argument(
        "task", nargs="*", metavar="TASK", help="Task text or a Markdown task file."
    )
    run_parser.add_argument(
        "-a", "--agent", choices=list(AGENTS), default="claude", help="Agent CLI (default: claude)."
    )
    run_parser.add_argument("-m", "--model", help="Model name, passed to the agent CLI.")
    run_parser.add_argument(
        "-t",
        "--thinking",
        choices=thinking_choices,
        help="Reasoning effort level, passed to the agent CLI.",
    )
    run_parser.add_argument("--cwd", type=Path, help="Working directory.")
    run_parser.add_argument(
        "--snapshot",
        action="store_true",
        help="Capture a git-safe workspace snapshot before running for conflict-checked rollback.",
    )
    _add_extension_arg(run_parser)
    _add_extension_flags(run_parser, extra_flags)
    run_parser.set_defaults(handler=_run, parser=run_parser)

    mcp_parser = commands.add_parser(
        "mcp",
        help="serve the python codemode tool over MCP",
        description="Serve the Small Python codemode tool over stdio MCP.",
    )
    mcp_parser.add_argument("--cwd", type=Path, help="Working directory for code execution.")
    mcp_parser.add_argument("--out", type=Path, help="Directory for full command output.")
    mcp_parser.add_argument(
        "--mcp-socket",
        type=Path,
        help="Optional private Unix socket serving session MCP servers.",
    )
    _add_extension_arg(mcp_parser)
    mcp_parser.set_defaults(handler=_mcp)

    ninep_parser = commands.add_parser(
        "9p",
        help="serve the OAFS tree over 9P2000 on a Unix socket",
        description="Serve the OAFS tree over 9P2000 on a private Unix domain socket.",
    )
    ninep_parser.add_argument("--cwd", type=Path, help="Working directory.")
    ninep_parser.add_argument(
        "--socket", type=Path, help="Socket path (default: <run dir>/9p.sock); dir must be 0700."
    )
    ninep_parser.set_defaults(handler=_ninep)

    acp_parser = commands.add_parser(
        "acp",
        help="serve Agent Client Protocol v1 over stdio",
        description="Expose Rio over the Agent Client Protocol (ACP v1) on stdin/stdout.",
    )
    acp_parser.add_argument(
        "-a", "--agent", choices=list(AGENTS), default="claude", help="Agent CLI (default: claude)."
    )
    acp_parser.add_argument("-m", "--model", help="Model name, passed to the agent CLI.")
    acp_parser.add_argument(
        "-t",
        "--thinking",
        choices=thinking_choices,
        help="Default reasoning effort level for new ACP sessions.",
    )
    _add_extension_arg(acp_parser)
    acp_parser.set_defaults(handler=_acp)

    ext_parser = commands.add_parser(
        "ext",
        help="inspect or run Rio extensions and workflow commands",
        description="List loaded extensions or run an extension-registered workflow command.",
    )
    ext_sub = ext_parser.add_subparsers(title="actions", metavar="ACTION", required=True)

    ext_list = ext_sub.add_parser("list", help="list loaded extensions and capabilities")
    _add_extension_arg(ext_list)
    ext_list.set_defaults(handler=_ext_list)

    ext_run = ext_sub.add_parser("run", help="run an extension-registered workflow command")
    ext_run.add_argument("command", metavar="COMMAND", help="Extension command name.")
    ext_run.add_argument("cmd_args", nargs="*", metavar="ARG", help="Arguments for the command.")
    ext_run.add_argument("--cwd", type=Path, help="Working directory.")
    ext_run.add_argument(
        "-a", "--agent", choices=list(AGENTS), default="claude", help="Default agent CLI."
    )
    ext_run.add_argument("-m", "--model", help="Default model name.")
    _add_extension_arg(ext_run)
    _add_extension_flags(ext_run, extra_flags)
    ext_run.set_defaults(handler=_ext_run)

    snap_parser = commands.add_parser(
        "snapshot",
        help="manage out-of-repo workspace snapshots",
        description="Create, list, and restore git-safe workspace snapshots.",
    )
    snap_sub = snap_parser.add_subparsers(title="actions", metavar="ACTION", required=True)

    snap_create = snap_sub.add_parser("create", help="create a workspace snapshot")
    snap_create.add_argument("--cwd", type=Path, help="Working directory.")
    snap_create.add_argument("--label", default="", help="Optional human-readable label.")
    snap_create.set_defaults(handler=_snapshot_create)

    snap_list = snap_sub.add_parser("list", help="list snapshots for a workspace")
    snap_list.add_argument("--cwd", type=Path, help="Working directory.")
    snap_list.set_defaults(handler=_snapshot_list)

    snap_restore = snap_sub.add_parser("restore", help="restore a workspace snapshot")
    snap_restore.add_argument("snapshot_id", metavar="SNAPSHOT_ID", help="Snapshot ID to restore.")
    snap_restore.add_argument("--cwd", type=Path, help="Working directory.")
    snap_restore.add_argument(
        "--force", action="store_true", help="Overwrite post-run local modifications."
    )
    snap_restore.set_defaults(handler=_snapshot_restore)

    steer_parser = commands.add_parser(
        "steer",
        help="send a steering or notification message to a running Rio agent",
        description="Deliver human or peer-agent steering to an active Rio run's inbox.",
    )
    steer_parser.add_argument(
        "message", nargs="*", metavar="MESSAGE", help="Steering or notification text."
    )
    steer_parser.add_argument("--list", action="store_true", help="List active Rio runs.")
    steer_parser.add_argument(
        "--run", dest="run_id", help="Target run ID (defaults to active cwd)."
    )
    steer_parser.add_argument("--cwd", type=Path, help="Match active run by working directory.")
    steer_parser.add_argument(
        "--from", dest="sender", default="human", help="Sender label (default: human)."
    )
    steer_parser.add_argument(
        "--source",
        choices=tuple(s for s in get_args(EventSource) if s != "mcp"),
        default="human",
        help="Event source (default: human).",
    )
    steer_parser.add_argument(
        "--kind",
        choices=tuple(k for k in get_args(EventKind) if k != "mcp_notification"),
        default="steer",
        help="Event kind (default: steer).",
    )
    steer_parser.add_argument(
        "--priority",
        choices=tuple(get_args(EventPriority)),
        default="high",
        help="Event priority (default: high).",
    )
    steer_parser.set_defaults(handler=_steer, parser=steer_parser)

    version_parser = commands.add_parser("version", help="print the installed version")
    version_parser.set_defaults(handler=_version)
    return parser


def _load_runtime(extra: Sequence[Path] = ()) -> tuple[ExtensionRuntime, list[Path]]:
    runtime = ExtensionRuntime()
    paths = discover_extension_paths(extra=extra)
    if paths:
        runtime.load_paths(paths)
    return runtime, paths


def app(argv: Sequence[str] | None = None) -> None:
    """Run the command-line application."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    preloaded_runtime: ExtensionRuntime | None = None
    preloaded_paths: list[Path] = []
    if raw_argv and raw_argv[0] in ("run", "ext"):
        try:
            preloaded_runtime, preloaded_paths = _load_runtime(_prescan_extensions(raw_argv[1:]))
        except ExtensionError as exc:
            _die(exc)
    extra_flags = preloaded_runtime.flags() if preloaded_runtime is not None else []
    parser = build_parser(extra_flags=extra_flags)
    args = parser.parse_args(raw_argv)
    args._ext_runtime = preloaded_runtime
    args._ext_paths = preloaded_paths
    args.handler(args)


def _execute_agent_run(
    *,
    task: str,
    agent: str,
    model: str | None,
    cwd: Path,
    thinking: str | None = None,
    snapshot: bool = False,
    runtime: ExtensionRuntime | None = None,
    ext_paths: Sequence[Path] = (),
    flag_values: dict[str, bool | str] | None = None,
    append_system: str = "",
) -> AgentRunResult:
    configured_servers = load_servers()
    ext_servers = runtime.mcp_servers() if runtime is not None else {}
    all_mcp_names = sorted(configured_servers.keys() | ext_servers.keys())
    direct_tools = [t["name"] for t in runtime.direct_mcp_tools()] if runtime is not None else []

    ensure_private_dir(runs_dir())
    home = ensure_private_dir(runs_dir() / uuid.uuid4().hex)
    snap_store: SnapshotStore | None = None
    snap_id: str | None = None
    if snapshot or load_snapshots_enabled():
        snap_store = SnapshotStore(cwd)
        snap_id = snap_store.create(label=f"run:{home.name}").snapshot_id

    ext_ctx = (
        ExtensionContext(
            cwd=cwd,
            run_dir=home,
            run_id=home.name,
            mode="run",
            runtime=runtime,
            agent_runner=lambda **kw: _execute_agent_run(
                runtime=runtime,
                ext_paths=ext_paths,
                flag_values=flag_values,
                **kw,
            ),
        )
        if runtime is not None
        else None
    )

    code = 0
    current_task = task
    iteration = 0
    try:
        while True:
            run = Run(
                task=current_task,
                cwd=cwd,
                home=home,
                model=model,
                thinking=thinking,
                mcp_servers=all_mcp_names,
                extensions=list(ext_paths),
                extension_flags=dict(flag_values or {}),
                direct_tools=direct_tools,
            )
            if append_system:
                run = replace(
                    run,
                    system_override=f"{run.system.rstrip()}\n\n{append_system}",
                )
            if runtime is not None and ext_ctx is not None:
                run = runtime.prepare_run(
                    run, agent=agent, run_id=home.name, iteration=iteration, ctx=ext_ctx
                )
            code = launch(AGENTS[agent](run), cwd)
            next_task = (
                runtime.finish_run(
                    run,
                    agent=agent,
                    run_id=home.name,
                    returncode=code,
                    cancelled=False,
                    iteration=iteration,
                    ctx=ext_ctx,
                )
                if runtime is not None and ext_ctx is not None
                else None
            )
            if code == 0 and next_task:
                current_task = next_task
                iteration += 1
                continue
            break
    finally:
        if snap_store is not None and snap_id is not None:
            with suppress(SnapshotError):
                snap_store.finalize(snap_id)
    return AgentRunResult(returncode=code, run_dir=home, snapshot_id=snap_id)


def _run(args: argparse.Namespace) -> None:
    task = _resolve_task(args.task)
    if not task:
        args.parser.error("a task or Markdown task file is required")
    try:
        validate_agent_thinking(args.agent, args.thinking)
    except ValueError as exc:
        _die(exc)
    cwd = _resolve_cwd(args.cwd)
    runtime: ExtensionRuntime | None = getattr(args, "_ext_runtime", None)
    ext_paths: list[Path] = getattr(args, "_ext_paths", [])
    flag_values = _extract_extension_flags(args, runtime) if runtime is not None else {}
    status.report("working")
    try:
        result = _execute_agent_run(
            task=task,
            agent=args.agent,
            model=args.model,
            thinking=args.thinking,
            cwd=cwd,
            snapshot=args.snapshot,
            runtime=runtime,
            ext_paths=ext_paths,
            flag_values=flag_values,
        )
    except KeyboardInterrupt:
        status.report("idle")
        raise SystemExit(130) from None
    except (ExtensionBlockedError, ExtensionError, SnapshotError, ValueError, OSError) as exc:
        status.report("error")
        _die(exc)
    status.report("done" if result.returncode == 0 else "error")
    print(f"Run: {result.run_dir}", file=sys.stderr)
    if result.snapshot_id is not None:
        print(f"Snapshot: {result.snapshot_id}", file=sys.stderr)
    if result.returncode:
        raise SystemExit(result.returncode)


def runs_dir() -> Path:
    """Where each run keeps its command output and generated agent configuration."""
    return Path.home() / ".rio" / "runs"


@contextmanager
def _exit_on_signals() -> Generator[None, None, None]:
    """Turn SIGTERM/SIGHUP into ``SystemExit`` so ``finally`` blocks restore launch files."""

    def _exit(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, _exit) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def launch(spec: Launch, cwd: Path) -> int:
    """Write the launch files, run the CLI, then restore whatever the files replaced."""
    with _exit_on_signals(), stage_launch_files(spec.files, cwd=cwd):
        argv, env = resolve_launch(spec)
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env)
        except FileNotFoundError:
            raise OSError(f"{spec.argv[0]} is not installed or not on PATH") from None
        try:
            return proc.wait()
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def _mcp(args: argparse.Namespace) -> None:
    cwd = (args.cwd or Path.cwd()).resolve()
    out = args.out or runs_dir() / uuid.uuid4().hex / "out"
    token = os.environ.pop("RIO_MCP_SOCKET_TOKEN", "")
    sock_path: Path | None = args.mcp_socket
    try:
        session_servers = fetch_session_servers(sock_path, token) if sock_path is not None else None
        servers = load_servers(session_servers=session_servers)
        runtime, _paths = _load_runtime(args.extensions)
        raw_flags = os.environ.get("RIO_EXT_FLAGS")
        if raw_flags:
            parsed_flags = json.loads(raw_flags)
            if isinstance(parsed_flags, dict):
                runtime.set_flag_values(
                    {
                        k: v
                        for k, v in parsed_flags.items()
                        if isinstance(k, str) and isinstance(v, (bool, str))
                    }
                )
    except (ExtensionError, ValueError) as exc:
        _die(exc)

    def _emit(event: dict[str, Any]) -> None:
        if sock_path is not None:
            emit_session_event(sock_path, token, event)

    # SIGTERM/SIGHUP unwind serve() so running calls are cancelled and /cmd jobs,
    # sockets, and external MCP servers are cleaned up.
    with _exit_on_signals():
        mcp.serve(
            mcp.Server(
                cwd,
                out.resolve(),
                servers=servers,
                on_event=_emit if sock_path is not None else None,
                extensions=runtime if runtime.loaded_extensions() else None,
            )
        )


def _ninep(args: argparse.Namespace) -> None:
    cwd = _resolve_cwd(args.cwd)
    run_dir = runs_dir() / uuid.uuid4().hex
    sock_path = (args.socket or run_dir / "9p.sock").absolute()
    server = mcp.Server(cwd, run_dir / "out", servers=load_servers())
    try:
        listener = ninep.NinepServer(server.vfs, sock_path)
    except OSError as exc:
        server.close()
        _die(exc)

    def _exit(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _exit)
    signal.signal(signal.SIGHUP, _exit)
    print(sock_path, flush=True)
    try:
        listener.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        listener.close()
        server.close()


def _acp(args: argparse.Namespace) -> None:
    try:
        validate_agent_thinking(args.agent, args.thinking)
        code = acp.serve(
            agent=args.agent,
            model=args.model,
            thinking=args.thinking,
            extensions=args.extensions,
        )
    except (ExtensionError, ValueError) as exc:
        _die(exc)
    if code:
        raise SystemExit(code)


def _ext_list(args: argparse.Namespace) -> None:
    runtime: ExtensionRuntime = args._ext_runtime
    loaded = runtime.loaded_extensions()
    if not loaded:
        print("(no extensions loaded)")
        return
    print("Extensions:")
    for ext in loaded:
        print(f"  {ext.name}\t(api v{ext.api_version})\t{ext.source}")
    if runtime.commands():
        print("Commands:")
        for cmd in runtime.commands():
            desc = f"\t{cmd.description}" if cmd.description else ""
            print(f"  {cmd.name}{desc}")
    if runtime.list_tools():
        print("Tools:")
        for tool in runtime.list_tools():
            print(f"  {tool.name}\t[{tool.exposure}]\t{tool.description}")
    if runtime.vfs_mounts():
        print("VFS:")
        for mount in runtime.vfs_mounts():
            print(f"  /mnt/{mount.namespace}/\t{mount.description}")
    if runtime.mcp_servers():
        print("MCP servers:")
        for name in sorted(runtime.mcp_servers()):
            print(f"  {name}")
    if runtime.flags():
        print("Flags:")
        for flag in runtime.flags():
            print(f"  --{flag.name}\t({flag.flag_type}, default={flag.default!r})")


def _ext_run(args: argparse.Namespace) -> None:
    cwd = _resolve_cwd(args.cwd)
    runtime: ExtensionRuntime = args._ext_runtime
    ext_paths: list[Path] = getattr(args, "_ext_paths", [])
    flag_values = _extract_extension_flags(args, runtime)
    ensure_private_dir(runs_dir())
    home = ensure_private_dir(runs_dir() / uuid.uuid4().hex)

    def _run_sub_agent(
        *,
        task: str,
        agent: str = args.agent,
        model: str | None = args.model,
        cwd: Path = cwd,
        snapshot: bool = False,
        append_system: str = "",
    ) -> AgentRunResult:
        return _execute_agent_run(
            task=task,
            agent=agent,
            model=model,
            cwd=cwd,
            snapshot=snapshot,
            runtime=runtime,
            ext_paths=ext_paths,
            flag_values=flag_values,
            append_system=append_system,
        )

    ctx = ExtensionContext(
        cwd=cwd,
        run_dir=home,
        run_id=home.name,
        mode="command",
        runtime=runtime,
        agent_runner=_run_sub_agent,
    )
    try:
        code = runtime.run_command(args.command, list(args.cmd_args), ctx)
    except (ExtensionBlockedError, ExtensionError, ValueError, OSError) as exc:
        _die(exc)
    if code:
        raise SystemExit(code)


def _snapshot_create(args: argparse.Namespace) -> None:
    cwd = _resolve_cwd(args.cwd)
    try:
        record = SnapshotStore(cwd).create(label=args.label)
    except SnapshotError as exc:
        _die(exc)
    print(record.snapshot_id)


def _snapshot_list(args: argparse.Namespace) -> None:
    cwd = _resolve_cwd(args.cwd)
    records = SnapshotStore(cwd).list()
    if not records:
        print("(no snapshots)")
        return
    for record in records:
        suffix = f"\t{record.label}" if record.label else ""
        print(f"{record.snapshot_id}\t{record.created_at}{suffix}")


def _snapshot_restore(args: argparse.Namespace) -> None:
    cwd = _resolve_cwd(args.cwd)
    try:
        result = SnapshotStore(cwd).restore(args.snapshot_id, force=args.force)
    except (SnapshotConflictError, SnapshotError) as exc:
        _die(exc)
    print(
        f"Restored {result.snapshot_id} "
        f"({len(result.restored)} updated, {len(result.removed)} removed)"
    )


def _steer(args: argparse.Namespace) -> None:
    root = runs_dir()
    if args.list:
        active = list_active_runs(root)
        if not active:
            print("(no active runs)")
            return
        for item in active:
            print(f"{item.run_id}\tpid={item.pid}\t{item.cwd}\t{item.started_at}")
        return
    body = " ".join(args.message).strip()
    if not body:
        args.parser.error("a steering message is required (or pass --list)")
    target_id: str | None = args.run_id
    if not target_id:
        cwd = _resolve_cwd(args.cwd)
        found = resolve_run_by_cwd(root, cwd)
        if found is None:
            _die(f"No active Rio run found for {cwd}")
        target_id = found.run_id
    source: EventSource = args.source
    kind: EventKind = args.kind
    priority: EventPriority = args.priority
    try:
        live = send_steering(
            root,
            target_id,
            body,
            source=source,
            kind=kind,
            sender=args.sender,
            priority=priority,
        )
    except (ValueError, FileNotFoundError, OSError) as exc:
        _die(exc)
    if live:
        print(f"Steered {target_id}")
    else:
        print(f"Queued for {target_id} (not running; delivered on its next turn)")


def _version(args: argparse.Namespace) -> None:
    print(current_version())


def _resolve_task(parts: Sequence[str]) -> str:
    """Join task arguments, expanding a sole Markdown task file."""
    task = " ".join(parts).strip()
    path = Path(task).expanduser()
    try:
        is_task_file = path.suffix.lower() == ".md" and path.is_file()
    except OSError:  # A long task can exceed the file name limit.
        is_task_file = False
    return path.read_text(encoding="utf-8") if is_task_file else task


def main() -> None:
    """Console-script entry point."""
    app(sys.argv[1:])


__all__ = ["app", "build_parser", "launch", "main"]
