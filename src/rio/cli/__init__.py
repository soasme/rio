"""Rio's command-line application."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import uuid
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from rio import acp, mcp
from rio.agents import AGENTS, Launch, Run, resolve_launch
from rio.cli import status
from rio.inbox import (
    EventKind,
    EventPriority,
    EventSource,
    list_active_runs,
    resolve_run_by_cwd,
    send_steering,
)
from rio.mcp_client import emit_session_event, fetch_session_servers, load_servers
from rio.snapshots import (
    SnapshotConflictError,
    SnapshotError,
    SnapshotStore,
    load_snapshots_enabled,
)
from rio.version import current_version


def build_parser() -> argparse.ArgumentParser:
    """Build Rio's command-line parser."""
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
    run_parser.add_argument("--cwd", type=Path, help="Working directory.")
    run_parser.add_argument(
        "--snapshot",
        action="store_true",
        help="Capture a git-safe workspace snapshot before running for conflict-checked rollback.",
    )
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
    mcp_parser.set_defaults(handler=_mcp)

    acp_parser = commands.add_parser(
        "acp",
        help="serve Agent Client Protocol v1 over stdio",
        description="Expose Rio over the Agent Client Protocol (ACP v1) on stdin/stdout.",
    )
    acp_parser.add_argument(
        "-a", "--agent", choices=list(AGENTS), default="claude", help="Agent CLI (default: claude)."
    )
    acp_parser.add_argument("-m", "--model", help="Model name, passed to the agent CLI.")
    acp_parser.set_defaults(handler=_acp)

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
        choices=("human", "agent", "system"),
        default="human",
        help="Event source (default: human).",
    )
    steer_parser.add_argument(
        "--kind",
        choices=("steer", "notify"),
        default="steer",
        help="Event kind (default: steer).",
    )
    steer_parser.add_argument(
        "--priority",
        choices=("normal", "high", "interrupt"),
        default="high",
        help="Event priority (default: high).",
    )
    steer_parser.set_defaults(handler=_steer, parser=steer_parser)

    version_parser = commands.add_parser("version", help="print the installed version")
    version_parser.set_defaults(handler=_version)
    return parser


def app(argv: Sequence[str] | None = None) -> None:
    """Run the command-line application."""
    parser = build_parser()
    args = parser.parse_args(argv)
    args.handler(args)


def _run(args: argparse.Namespace) -> None:
    task = _resolve_task(args.task)
    if not task:
        args.parser.error("a task or Markdown task file is required")
    cwd = (args.cwd or Path.cwd()).resolve()
    if not cwd.is_dir():
        print(f"rio: error: Working directory does not exist: {cwd}", file=sys.stderr)
        raise SystemExit(1)
    try:
        configured = sorted(load_servers().keys())
    except ValueError as exc:
        print(f"rio: error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    home = runs_dir() / uuid.uuid4().hex
    home.mkdir(parents=True)
    snap_store: SnapshotStore | None = None
    snap_id: str | None = None
    if args.snapshot or load_snapshots_enabled():
        try:
            snap_store = SnapshotStore(cwd)
            snap_id = snap_store.create(label=f"run:{home.name}").snapshot_id
        except SnapshotError as exc:
            print(f"rio: error: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
    run = Run(task=task, cwd=cwd, home=home, model=args.model, mcp_servers=configured)
    status.report("working")
    try:
        code = launch(AGENTS[args.agent](run), cwd)
    except KeyboardInterrupt:
        status.report("idle")
        raise SystemExit(130) from None
    except OSError as exc:
        status.report("error")
        print(f"rio: error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        if snap_store is not None and snap_id is not None:
            with suppress(SnapshotError):
                snap_store.finalize(snap_id)
    status.report("done" if code == 0 else "error")
    print(f"Run: {home}", file=sys.stderr)
    if snap_id is not None:
        print(f"Snapshot: {snap_id}", file=sys.stderr)
    if code:
        raise SystemExit(code)


def runs_dir() -> Path:
    """Where each run keeps its command output and generated agent configuration."""
    return Path.home() / ".rio" / "runs"


def launch(spec: Launch, cwd: Path) -> int:
    """Write the launch files, run the CLI, then restore whatever the files replaced."""
    saved = {path: path.read_bytes() if path.exists() else None for path in spec.files}
    try:
        for path, text in spec.files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        argv, env = resolve_launch(spec)
        try:
            return subprocess.run(argv, cwd=cwd, env=env).returncode
        except FileNotFoundError:
            raise OSError(f"{spec.argv[0]} is not installed or not on PATH") from None
    finally:
        for path, old in saved.items():
            if old is None:
                path.unlink(missing_ok=True)
                with suppress(OSError):
                    path.parent.rmdir()  # only if Rio's file was all it held
            else:
                path.write_bytes(old)


def _mcp(args: argparse.Namespace) -> None:
    cwd = (args.cwd or Path.cwd()).resolve()
    out = args.out or runs_dir() / uuid.uuid4().hex / "out"
    token = os.environ.get("RIO_MCP_SOCKET_TOKEN", "")
    sock_path: Path | None = args.mcp_socket
    try:
        session_servers = (
            fetch_session_servers(sock_path, token) if sock_path is not None else None
        )
        servers = load_servers(session_servers=session_servers)
    except ValueError as exc:
        print(f"rio: error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    def _emit(event: dict[str, Any]) -> None:
        if sock_path is not None:
            emit_session_event(sock_path, token, event)

    mcp.serve(
        mcp.Server(
            cwd,
            out.resolve(),
            servers=servers,
            on_event=_emit if sock_path is not None else None,
        )
    )


def _acp(args: argparse.Namespace) -> None:
    code = acp.serve(agent=args.agent, model=args.model)
    if code:
        raise SystemExit(code)


def _snapshot_cwd(raw: Path | None) -> Path:
    cwd = (raw or Path.cwd()).resolve()
    if not cwd.is_dir():
        print(f"rio: error: Working directory does not exist: {cwd}", file=sys.stderr)
        raise SystemExit(1)
    return cwd


def _snapshot_create(args: argparse.Namespace) -> None:
    cwd = _snapshot_cwd(args.cwd)
    try:
        record = SnapshotStore(cwd).create(label=args.label)
    except SnapshotError as exc:
        print(f"rio: error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(record.snapshot_id)


def _snapshot_list(args: argparse.Namespace) -> None:
    cwd = _snapshot_cwd(args.cwd)
    records = SnapshotStore(cwd).list()
    if not records:
        print("(no snapshots)")
        return
    for record in records:
        suffix = f"\t{record.label}" if record.label else ""
        print(f"{record.snapshot_id}\t{record.created_at}{suffix}")


def _snapshot_restore(args: argparse.Namespace) -> None:
    cwd = _snapshot_cwd(args.cwd)
    try:
        result = SnapshotStore(cwd).restore(args.snapshot_id, force=args.force)
    except (SnapshotConflictError, SnapshotError) as exc:
        print(f"rio: error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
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
        cwd = _snapshot_cwd(args.cwd)
        found = resolve_run_by_cwd(root, cwd)
        if found is None:
            print(f"rio: error: No active Rio run found for {cwd}", file=sys.stderr)
            raise SystemExit(1)
        target_id = found.run_id
    source: EventSource = args.source
    kind: EventKind = args.kind
    priority: EventPriority = args.priority
    try:
        send_steering(
            root,
            target_id,
            body,
            source=source,
            kind=kind,
            sender=args.sender,
            priority=priority,
        )
    except (ValueError, FileNotFoundError, OSError) as exc:
        print(f"rio: error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Steered {target_id}")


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
