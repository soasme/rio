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
from rio.mcp_client import emit_session_event, fetch_session_servers, load_servers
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
    status.report("done" if code == 0 else "error")
    print(f"Run: {home}", file=sys.stderr)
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
