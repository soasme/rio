"""Rio's command-line application."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any, NoReturn, TextIO, get_args

from rio import acp, api, mcp
from rio._util import ensure_private_dir, guard_stdout
from rio.acp_broker import emit_session_event, fetch_session_servers
from rio.agents import (
    AGENTS,
    OUTPUT_FORMATS,
    THINKING_LABELS,
    Launch,
    OutputFormat,
    validate_agent_thinking,
)
from rio.api import _exit_on_signals, _Launcher, _LaunchOutcome, launch_spec, runs_dir
from rio.cli import progress, status
from rio.extensions.config import set_enabled
from rio.extensions.runtime import ExtensionRuntime, discover_extension_paths
from rio.extensions.types import (
    AgentRunResult,
    CliUi,
    ExtensionBlockedError,
    ExtensionContext,
    ExtensionError,
    FinalOutputEvent,
    FlagDefinition,
    RunDefaults,
    RunUiFinish,
    RunUiStart,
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
from rio.prompts import TEMPLATE_NAME_RE, render_prompt
from rio.sessions import (
    SessionRecord,
    format_session_history,
    format_session_list,
    list_sessions,
    load_session_history,
    resolve_session,
)
from rio.snapshots import (
    SnapshotConflictError,
    SnapshotError,
    SnapshotStore,
)
from rio.version import current_version


def _emit_json(payload: dict[str, Any], *, stream: TextIO | None = None) -> None:
    target = sys.stdout if stream is None else stream
    print(json.dumps(payload, separators=(",", ":")), file=target, flush=True)


def _add_extension_flags(
    parser: argparse.ArgumentParser,
    extra_flags: Sequence[FlagDefinition],
    *,
    output_format: OutputFormat = "compact",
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
            _die(
                ExtensionError(f"extension {flag.extension}: flag {opt} conflicts with rio"),
                output_format=output_format,
            )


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


def _die(
    message: object,
    code: int = 1,
    *,
    output_format: OutputFormat = "compact",
    stream: TextIO | None = None,
) -> NoReturn:
    if output_format == "json":
        _emit_json({"type": "rio.error", "error": str(message), "returncode": code}, stream=stream)
    else:
        print(f"rio: error: {message}", file=sys.stderr)
    raise SystemExit(code) from None


def _resolve_cwd(raw: Path | None, *, output_format: OutputFormat = "compact") -> Path:
    cwd = (raw or Path.cwd()).resolve()
    if not cwd.is_dir():
        _die(f"Working directory does not exist: {cwd}", output_format=output_format)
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


def _add_mcp_config_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mcp-config",
        dest="mcp_configs",
        action="append",
        type=Path,
        default=[],
        help="Load this MCP server config JSON file instead of <cwd>/.mcp.json (repeatable).",
    )


def _add_format_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        choices=OUTPUT_FORMATS,
        default="compact",
        help="Output format: compact (default) or json.",
    )


def _prescan_extensions(argv: Sequence[str]) -> list[Path]:
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    _add_extension_arg(pre)
    ns, _ = pre.parse_known_args(list(argv))
    return list(ns.extensions)


def _prescan_format(argv: Sequence[str]) -> OutputFormat:
    for idx, token in enumerate(argv):
        if token == "--":
            break
        if token == "--format=json":
            return "json"
        if token == "--format" and idx + 1 < len(argv) and argv[idx + 1] == "json":
            return "json"
    return "compact"


def build_parser(
    *,
    extra_flags: Sequence[FlagDefinition] = (),
    output_format: OutputFormat = "compact",
) -> argparse.ArgumentParser:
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
        "-a", "--agent", choices=list(AGENTS), help="Agent CLI (default: claude)."
    )
    run_parser.add_argument(
        "-r",
        "--resume",
        metavar="RUN",
        help="Send TASK as the next message of an earlier run (ID or unique prefix).",
    )
    run_parser.add_argument(
        "--verify",
        metavar="CMD",
        help="Shell command that must pass before the run is done; failures go back to the agent.",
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
    _add_format_arg(run_parser)
    _add_mcp_config_arg(run_parser)
    _add_extension_arg(run_parser)
    _add_extension_flags(run_parser, extra_flags, output_format=output_format)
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
    _add_mcp_config_arg(mcp_parser)
    _add_extension_arg(mcp_parser)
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
    acp_parser.add_argument(
        "-t",
        "--thinking",
        choices=thinking_choices,
        help="Default reasoning effort level for new ACP sessions.",
    )
    _add_mcp_config_arg(acp_parser)
    _add_extension_arg(acp_parser)
    acp_parser.set_defaults(handler=_acp)

    ext_parser = commands.add_parser(
        "ext",
        help="inspect or run Rio extensions and workflow commands",
        description=(
            "List loaded extensions, run an extension-registered workflow command, "
            "or turn an extension on or off in config.json."
        ),
    )
    ext_sub = ext_parser.add_subparsers(title="actions", metavar="ACTION", required=True)

    ext_list = ext_sub.add_parser("list", help="list loaded extensions and capabilities")
    _add_format_arg(ext_list)
    _add_extension_arg(ext_list)
    ext_list.set_defaults(handler=_ext_list)

    for action, on in (("enable", True), ("disable", False)):
        ext_toggle = ext_sub.add_parser(
            action, help=f"{action} an extension in config.json, for every later rio command"
        )
        ext_toggle.add_argument(
            "name", metavar="NAME", help="Installed module (e.g. rio_web), file, or package dir."
        )
        ext_toggle.set_defaults(handler=_ext_toggle, on=on)

    ext_run = ext_sub.add_parser("run", help="run an extension-registered workflow command")
    ext_run.add_argument("command", metavar="COMMAND", help="Extension command name.")
    ext_run.add_argument("cmd_args", nargs="*", metavar="ARG", help="Arguments for the command.")
    ext_run.add_argument("--cwd", type=Path, help="Working directory.")
    ext_run.add_argument(
        "-a", "--agent", choices=list(AGENTS), default="claude", help="Default agent CLI."
    )
    ext_run.add_argument("-m", "--model", help="Default model name.")
    ext_run.add_argument(
        "-t",
        "--thinking",
        choices=thinking_choices,
        help="Default reasoning effort level, passed to the agent CLI.",
    )
    ext_run.add_argument(
        "--verify",
        metavar="CMD",
        help="Default shell command that must pass before a run finishes.",
    )
    _add_mcp_config_arg(ext_run)
    _add_extension_arg(ext_run)
    _add_extension_flags(ext_run, extra_flags, output_format=output_format)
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
    _add_format_arg(snap_create)
    snap_create.set_defaults(handler=_snapshot_create)

    snap_list = snap_sub.add_parser("list", help="list snapshots for a workspace")
    snap_list.add_argument("--cwd", type=Path, help="Working directory.")
    _add_format_arg(snap_list)
    snap_list.set_defaults(handler=_snapshot_list)

    snap_diff = snap_sub.add_parser("diff", help="show what changed since a snapshot")
    snap_diff.add_argument("snapshot_id", metavar="SNAPSHOT_ID", help="Snapshot ID to compare.")
    snap_diff.add_argument("--cwd", type=Path, help="Working directory.")
    _add_format_arg(snap_diff)
    snap_diff.set_defaults(handler=_snapshot_diff)

    snap_restore = snap_sub.add_parser("restore", help="restore a workspace snapshot")
    snap_restore.add_argument("snapshot_id", metavar="SNAPSHOT_ID", help="Snapshot ID to restore.")
    snap_restore.add_argument("--cwd", type=Path, help="Working directory.")
    snap_restore.add_argument(
        "--force", action="store_true", help="Overwrite post-run local modifications."
    )
    _add_format_arg(snap_restore)
    snap_restore.set_defaults(handler=_snapshot_restore)

    steer_parser = commands.add_parser(
        "steer",
        help="send a steering or notification message to a running Rio agent",
        description="Deliver human or peer-agent steering to an active Rio run's inbox.",
    )
    steer_parser.add_argument(
        "message",
        nargs="*",
        metavar="[SESSION_ID] MESSAGE",
        help="Optional session ID or 8+ hex ID prefix, then the steering or notification text.",
    )
    steer_parser.add_argument("--list", action="store_true", help="List active Rio runs.")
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
    _add_format_arg(steer_parser)
    steer_parser.set_defaults(handler=_steer, parser=steer_parser)

    session_parser = commands.add_parser(
        "session",
        help="inspect recorded session history",
        description="Inspect the full history of a session by ID, prefix, or latest.",
    )
    session_parser.add_argument(
        "session_id",
        nargs="?",
        metavar="SESSION_ID",
        help="Session ID, unique prefix, 'session:<id>', or 'last' (default: latest).",
    )
    session_parser.add_argument(
        "--list",
        action="store_true",
        help="List recent recorded sessions.",
    )
    session_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum sessions to show with --list (default: 20).",
    )
    _add_format_arg(session_parser)
    session_parser.set_defaults(handler=_session)

    version_parser = commands.add_parser("version", help="print the installed version")
    _add_format_arg(version_parser)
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
    prescanned_format = _prescan_format(raw_argv)
    # `ext enable|disable` edit config.json only: a broken extension must not block its own disable
    edits_config = raw_argv[:1] == ["ext"] and raw_argv[1:2] in (["enable"], ["disable"])
    if raw_argv and raw_argv[0] in ("run", "ext") and not edits_config:
        try:
            preloaded_runtime, preloaded_paths = _load_runtime(_prescan_extensions(raw_argv[1:]))
        except ExtensionError as exc:
            _die(exc, output_format=prescanned_format)
    extra_flags = preloaded_runtime.flags() if preloaded_runtime is not None else []
    parser = build_parser(extra_flags=extra_flags, output_format=prescanned_format)
    args = parser.parse_args(raw_argv)
    args._ext_runtime = preloaded_runtime
    args._ext_paths = preloaded_paths
    args.handler(args)


def launch(spec: Launch, cwd: Path) -> int:
    """Write the launch files, run the CLI, then restore whatever the files replaced."""
    return launch_spec(spec, cwd).returncode


_DEFAULT_LAUNCH = launch


def _wrap_custom_launch(fn: Callable[[Launch, Path], int]) -> _Launcher:
    def _launcher(
        spec: Launch,
        cwd: Path,
        _output_format: OutputFormat,
        _capture_output: bool,
        _on_stdout: Callable[[str], None] | None,
        _on_event: Callable[[dict[str, Any]], None] | None,
        _cancel: Any,
    ) -> _LaunchOutcome:
        return _LaunchOutcome(returncode=fn(spec, cwd))

    return _launcher


def _active_launcher() -> _Launcher | None:
    return None if launch is _DEFAULT_LAUNCH else _wrap_custom_launch(launch)


def _execute_agent_run(
    *,
    task: str,
    agent: str,
    model: str | None,
    cwd: Path,
    thinking: str | None = None,
    output_format: OutputFormat = "compact",
    snapshot: bool = False,
    mcp_configs: Sequence[Path] = (),
    runtime: ExtensionRuntime | None = None,
    ext_paths: Sequence[Path] = (),
    flag_values: dict[str, bool | str] | None = None,
    append_system: str = "",
    capture_output: bool = False,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    run_id: str | None = None,
    resume: str | None = None,
    verify: str | None = None,
) -> api.RunResult:
    return api.run(
        task,
        agent=agent,
        model=model,
        thinking=thinking,
        cwd=cwd,
        output_format=output_format,
        snapshot=snapshot,
        mcp_configs=mcp_configs,
        extensions=ext_paths,
        extension_runtime=runtime,
        extension_flags=flag_values,
        append_system=append_system,
        capture_output=capture_output,
        on_event=on_event,
        run_id=run_id,
        resume=resume,
        verify=verify,
        _launcher=_active_launcher(),
    )


def _run(args: argparse.Namespace) -> None:
    fmt: OutputFormat = args.format
    try:
        task = _resolve_task(args.task)
    except (FileNotFoundError, ValueError, OSError) as exc:
        _die(exc, output_format=fmt)
    if not task:
        args.parser.error("a task or Markdown task file is required")
    prior: SessionRecord | None = None
    if args.resume:
        try:
            prior = api.resume_target(args.resume, agent=args.agent, cwd=args.cwd)
        except (FileNotFoundError, ValueError) as exc:
            _die(exc, output_format=fmt)
        args.agent = prior.agent
        args.cwd = Path(prior.cwd)
    args.agent = args.agent or "claude"
    resume = prior.run_id if prior is not None else None
    try:
        validate_agent_thinking(args.agent, args.thinking)
    except ValueError as exc:
        _die(exc, output_format=fmt)
    cwd = _resolve_cwd(args.cwd, output_format=fmt)
    runtime: ExtensionRuntime | None = getattr(args, "_ext_runtime", None)
    ext_paths: list[Path] = getattr(args, "_ext_paths", [])
    flag_values = _extract_extension_flags(args, runtime) if runtime is not None else {}
    status.report("working")
    if fmt == "json":
        with guard_stdout() as protocol_out:
            try:
                result = _execute_agent_run(
                    task=task,
                    agent=args.agent,
                    model=args.model,
                    thinking=args.thinking,
                    output_format=fmt,
                    cwd=cwd,
                    snapshot=args.snapshot,
                    mcp_configs=args.mcp_configs,
                    runtime=runtime,
                    ext_paths=ext_paths,
                    flag_values=flag_values,
                    on_event=lambda ev: _emit_json(ev, stream=protocol_out),
                    resume=resume,
                    verify=args.verify,
                )
            except KeyboardInterrupt:
                status.report("idle")
                raise SystemExit(130) from None
            except (
                ExtensionBlockedError,
                ExtensionError,
                SnapshotError,
                ValueError,
                OSError,
            ) as exc:
                status.report("error")
                _die(exc, output_format=fmt, stream=protocol_out)
            status.report("done" if result.returncode == 0 else "error")
            _emit_json(result.to_dict(), stream=protocol_out)
            if result.returncode:
                raise SystemExit(result.returncode)
        return
    ui_provider = runtime.ui_provider() if runtime is not None else None
    use_custom_ui = (
        fmt == "compact" and ui_provider is not None and os.environ.get("RIO_PROGRESS") != "0"
    )
    use_human_ui = _active_launcher() is None and (
        use_custom_ui or progress.enabled(sys.stderr, output_format=fmt)
    )
    if use_human_ui:
        run_id = prior.run_id if prior is not None else uuid.uuid4().hex
        run_dir = prior.run_dir if prior is not None else ensure_private_dir(runs_dir() / run_id)
        start_info = RunUiStart(
            task=task,
            agent=args.agent,
            model=args.model,
            thinking=args.thinking,
            cwd=cwd,
            stream=sys.stderr,
            run_id=run_id,
            run_dir=run_dir,
        )
        ui: CliUi
        if ui_provider is not None and runtime is not None:
            ui_ctx = ExtensionContext(
                cwd=cwd,
                run_dir=run_dir,
                run_id=run_id,
                mode="run",
                runtime=runtime,
                flag_overrides=flag_values,
            )
            ui = ui_provider.create(start_info, ui_ctx)
        else:
            ui = progress.DefaultCliUi()
        state = progress.ProgressState()
        started_at = time.monotonic()

        def _handle_ui_event(event: dict[str, Any]) -> None:
            progress.apply_event(state, event)
            ui.on_event(event)

        ui.start(start_info)
        try:
            result = _execute_agent_run(
                task=task,
                agent=args.agent,
                model=args.model,
                thinking=args.thinking,
                output_format="json",
                cwd=cwd,
                snapshot=args.snapshot,
                mcp_configs=args.mcp_configs,
                runtime=runtime,
                ext_paths=ext_paths,
                flag_values=flag_values,
                capture_output=True,
                on_event=_handle_ui_event,
                run_id=None if prior is not None else run_id,
                resume=resume,
                verify=args.verify,
            )
        except KeyboardInterrupt:
            wall_s = max(0.0, time.monotonic() - started_at)
            ui.finish(
                RunUiFinish(
                    text="",
                    status_bar="",
                    run_id=run_id,
                    run_dir=run_dir,
                    agent=args.agent,
                    model=args.model,
                    returncode=130,
                    wall_duration_s=wall_s,
                    api_duration_s=state.usage.api_duration_s,
                    usage=state.usage,
                    interrupted=True,
                )
            )
            status.report("idle")
            raise SystemExit(130) from None
        except (ExtensionBlockedError, ExtensionError, SnapshotError, ValueError, OSError) as exc:
            wall_s = max(0.0, time.monotonic() - started_at)
            ui.finish(
                RunUiFinish(
                    text="",
                    status_bar="",
                    run_id=run_id,
                    run_dir=run_dir,
                    agent=args.agent,
                    model=args.model,
                    returncode=1,
                    wall_duration_s=wall_s,
                    api_duration_s=state.usage.api_duration_s,
                    usage=state.usage,
                    stderr=str(exc),
                    interrupted=True,
                )
            )
            status.report("error")
            _die(exc, output_format=fmt)
        wall_s = max(0.0, time.monotonic() - started_at)
        api_s = state.usage.api_duration_s
        status.report("done" if result.returncode == 0 else "error")
        final_text = state.resolved_final_text()
        template = progress.load_status_bar_template()
        status_bar = progress.render_status_bar(
            template,
            run_id=result.run_id,
            run_dir=result.run_dir,
            agent=args.agent,
            model=args.model,
            returncode=result.returncode,
            duration_s=wall_s,
            api_duration_s=api_s,
            usage=state.usage,
            snapshot_id=result.snapshot_id,
            hyperlink=True,
        )
        if runtime is not None:
            out_ctx = ExtensionContext(
                cwd=cwd,
                run_dir=result.run_dir,
                run_id=result.run_id,
                mode="run",
                runtime=runtime,
                flag_overrides=flag_values,
            )
            transformed = runtime.dispatch_final_output(
                FinalOutputEvent(
                    text=final_text,
                    status_bar=status_bar,
                    run_id=result.run_id,
                    run_dir=result.run_dir,
                    agent=args.agent,
                    model=args.model,
                    returncode=result.returncode,
                    snapshot_id=result.snapshot_id,
                    duration_s=wall_s,
                    api_duration_s=api_s,
                    usage=state.usage,
                ),
                out_ctx,
            )
            final_text = transformed.text
            status_bar = transformed.status_bar
        ui.finish(
            RunUiFinish(
                text=final_text,
                status_bar=status_bar,
                run_id=result.run_id,
                run_dir=result.run_dir,
                agent=args.agent,
                model=args.model,
                returncode=result.returncode,
                snapshot_id=result.snapshot_id,
                wall_duration_s=wall_s,
                api_duration_s=api_s,
                usage=state.usage,
                stderr=result.stderr,
                interrupted=False,
            )
        )
        if result.returncode:
            raise SystemExit(result.returncode)
        return
    try:
        result = _execute_agent_run(
            task=task,
            agent=args.agent,
            model=args.model,
            thinking=args.thinking,
            output_format=fmt,
            cwd=cwd,
            snapshot=args.snapshot,
            mcp_configs=args.mcp_configs,
            runtime=runtime,
            ext_paths=ext_paths,
            flag_values=flag_values,
            resume=resume,
            verify=args.verify,
        )
    except KeyboardInterrupt:
        status.report("idle")
        raise SystemExit(130) from None
    except (ExtensionBlockedError, ExtensionError, SnapshotError, ValueError, OSError) as exc:
        status.report("error")
        _die(exc, output_format=fmt)
    status.report("done" if result.returncode == 0 else "error")
    print(f"Run: {result.run_dir}", file=sys.stderr)
    if result.snapshot_id is not None:
        print(f"Snapshot: {result.snapshot_id}", file=sys.stderr)
    if result.returncode:
        raise SystemExit(result.returncode)


def _mcp(args: argparse.Namespace) -> None:
    cwd = (args.cwd or Path.cwd()).resolve()
    out = args.out or runs_dir() / uuid.uuid4().hex / "out"
    token = os.environ.pop("RIO_MCP_SOCKET_TOKEN", "")
    inbox_key = os.environ.pop("RIO_INBOX_KEY", "")
    sock_path: Path | None = args.mcp_socket
    try:
        session_servers = fetch_session_servers(sock_path, token) if sock_path is not None else None
        servers = load_servers(
            session_servers=session_servers, extra_configs=args.mcp_configs, cwd=cwd
        )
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
                inbox_key=inbox_key,
            )
        )


def _acp(args: argparse.Namespace) -> None:
    try:
        validate_agent_thinking(args.agent, args.thinking)
        code = acp.serve(
            agent=args.agent,
            model=args.model,
            thinking=args.thinking,
            mcp_configs=args.mcp_configs,
            extensions=args.extensions,
        )
    except (ExtensionError, ValueError) as exc:
        _die(exc)
    if code:
        raise SystemExit(code)


def _ext_list(args: argparse.Namespace) -> None:
    runtime: ExtensionRuntime = args._ext_runtime
    loaded = runtime.loaded_extensions()
    backend = runtime.backend()
    ui_provider = runtime.ui_provider()
    if args.format == "json":
        backend_info: dict[str, Any] | None = None
        if backend is not None:
            backend_info = {
                "name": backend.name,
                "description": backend.description,
                "extension": backend.extension,
                "capabilities": [
                    cap
                    for cap, enabled in (
                        ("cmd", backend.cmd is not None),
                        ("workspace", backend.workspace is not None),
                        ("net", backend.net is not None),
                        ("env", backend.env is not None),
                    )
                    if enabled
                ],
            }
        ui_info: dict[str, Any] | None = (
            {
                "name": ui_provider.name,
                "description": ui_provider.description,
                "extension": ui_provider.extension,
            }
            if ui_provider is not None
            else None
        )
        _emit_json(
            {
                "extensions": [asdict(ext) for ext in loaded],
                "commands": [
                    {
                        "name": cmd.name,
                        "description": cmd.description,
                        "extension": cmd.extension,
                    }
                    for cmd in runtime.commands()
                ],
                "tools": [
                    {
                        "name": tool.name,
                        "exposure": tool.exposure,
                        "description": tool.description,
                        "extension": tool.extension,
                    }
                    for tool in runtime.list_tools()
                ],
                "vfs": [
                    {
                        "namespace": mount.namespace,
                        "path": f"/mnt/{mount.namespace}/",
                        "description": mount.description,
                        "extension": mount.extension,
                    }
                    for mount in runtime.vfs_mounts()
                ],
                "mcp_servers": sorted(runtime.mcp_servers()),
                "flags": [asdict(flag) for flag in runtime.flags()],
                "backend": backend_info,
                "ui": ui_info,
            }
        )
        return
    if not loaded:
        print("(no extensions loaded)")
        return
    print("Extensions:")
    for ext in loaded:
        print(f"  {ext.name}\t(api v{ext.api_version})\t{ext.source}")
    if backend is not None:
        caps = ",".join(
            cap
            for cap, enabled in (
                ("cmd", backend.cmd is not None),
                ("workspace", backend.workspace is not None),
                ("net", backend.net is not None),
                ("env", backend.env is not None),
            )
            if enabled
        )
        desc = f"\t{backend.description}" if backend.description else ""
        print("Backend:")
        print(f"  {backend.name}\t[{caps}]{desc}")
    if ui_provider is not None:
        desc = f"\t{ui_provider.description}" if ui_provider.description else ""
        print("UI:")
        print(f"  {ui_provider.name}{desc}")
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


def _ext_toggle(args: argparse.Namespace) -> None:
    try:
        changed = set_enabled(args.name, args.on)
    except ExtensionError as exc:
        _die(exc)
    state = "enabled" if args.on else "disabled"
    print(f"{args.name} {state}" if changed else f"{args.name} is already {state}")


def _ext_run(args: argparse.Namespace) -> None:
    try:
        validate_agent_thinking(args.agent, args.thinking)
    except ValueError as exc:
        _die(exc)
    cwd = _resolve_cwd(args.cwd)
    runtime: ExtensionRuntime = args._ext_runtime
    ext_paths: list[Path] = getattr(args, "_ext_paths", [])
    flag_values = _extract_extension_flags(args, runtime)
    run_defaults = RunDefaults(
        agent=args.agent,
        model=args.model,
        thinking=args.thinking,
        verify=args.verify,
        mcp_configs=tuple(args.mcp_configs),
        extensions=tuple(args.extensions),
        extension_flags=dict(flag_values),
    )
    ensure_private_dir(runs_dir())
    home = ensure_private_dir(runs_dir() / uuid.uuid4().hex)

    def _run_sub_agent(
        *,
        task: str,
        agent: str = args.agent,
        model: str | None = args.model,
        thinking: str | None = args.thinking,
        verify: str | None = args.verify,
        cwd: Path = cwd,
        snapshot: bool = False,
        append_system: str = "",
        output_format: OutputFormat = "compact",
    ) -> AgentRunResult:
        res = _execute_agent_run(
            task=task,
            agent=agent,
            model=model,
            thinking=thinking,
            verify=verify,
            cwd=cwd,
            output_format=output_format,
            snapshot=snapshot,
            mcp_configs=args.mcp_configs,
            runtime=runtime,
            ext_paths=ext_paths,
            flag_values=flag_values,
            append_system=append_system,
        )
        return AgentRunResult(
            returncode=res.returncode, run_dir=res.run_dir, snapshot_id=res.snapshot_id
        )

    ctx = ExtensionContext(
        cwd=cwd,
        run_dir=home,
        run_id=home.name,
        mode="command",
        runtime=runtime,
        agent_runner=_run_sub_agent,
        run_defaults=run_defaults,
    )
    try:
        code = runtime.run_command(args.command, list(args.cmd_args), ctx)
    except (ExtensionBlockedError, ExtensionError, ValueError, OSError) as exc:
        _die(exc)
    finally:
        with suppress(OSError):
            home.rmdir()  # only if the command left nothing in it
    if code:
        raise SystemExit(code)


def _snapshot_create(args: argparse.Namespace) -> None:
    fmt: OutputFormat = args.format
    cwd = _resolve_cwd(args.cwd, output_format=fmt)
    try:
        record = SnapshotStore(cwd).create(label=args.label)
    except SnapshotError as exc:
        _die(exc, output_format=fmt)
    if fmt == "json":
        _emit_json(asdict(record))
        return
    print(record.snapshot_id)


def _snapshot_list(args: argparse.Namespace) -> None:
    fmt: OutputFormat = args.format
    cwd = _resolve_cwd(args.cwd, output_format=fmt)
    records = SnapshotStore(cwd).list()
    if fmt == "json":
        _emit_json({"snapshots": [asdict(record) for record in records]})
        return
    if not records:
        print("(no snapshots)")
        return
    for record in records:
        suffix = f"\t{record.label}" if record.label else ""
        print(f"{record.snapshot_id}\t{record.created_at}{suffix}")


def _snapshot_diff(args: argparse.Namespace) -> None:
    fmt: OutputFormat = args.format
    cwd = _resolve_cwd(args.cwd, output_format=fmt)
    try:
        diff = SnapshotStore(cwd).diff(args.snapshot_id)
    except SnapshotError as exc:
        _die(exc, output_format=fmt)
    if fmt == "json":
        _emit_json({"snapshot_id": args.snapshot_id, "diff": diff})
        return
    sys.stdout.write(diff)


def _snapshot_restore(args: argparse.Namespace) -> None:
    fmt: OutputFormat = args.format
    cwd = _resolve_cwd(args.cwd, output_format=fmt)
    try:
        result = SnapshotStore(cwd).restore(args.snapshot_id, force=args.force)
    except (SnapshotConflictError, SnapshotError) as exc:
        _die(exc, output_format=fmt)
    if fmt == "json":
        _emit_json(asdict(result))
        return
    print(
        f"Restored {result.snapshot_id} "
        f"({len(result.restored)} updated, {len(result.removed)} removed)"
    )


def _steer_session(word: str, root: Path) -> str | None:
    """Return the session ID that ``word`` names, or None when ``word`` is message text."""
    if not (root / word).is_dir() and not re.fullmatch(r"[0-9a-f]{8,}", word):
        return None
    try:
        return resolve_session(word, root=root).name
    except FileNotFoundError:
        return None


def _steer(args: argparse.Namespace) -> None:
    fmt: OutputFormat = args.format
    root = runs_dir()
    if args.list:
        active = list_active_runs(root)
        if fmt == "json":
            _emit_json({"runs": [asdict(item) for item in active]})
            return
        if not active:
            print("(no active runs)")
            return
        for item in active:
            print(f"{item.run_id}\tpid={item.pid}\t{item.cwd}\t{item.started_at}")
        return
    words: list[str] = list(args.message)
    target_id = _steer_session(words[0], root) if words else None
    if target_id:
        words = words[1:]
    body = " ".join(words).strip()
    if not body:
        args.parser.error("a steering message is required (or pass --list)")
    if not target_id:
        cwd = _resolve_cwd(args.cwd, output_format=fmt)
        found = resolve_run_by_cwd(root, cwd)
        if found is None:
            _die(f"No active Rio run found for {cwd}", output_format=fmt)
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
        _die(exc, output_format=fmt)
    if fmt == "json":
        _emit_json(
            {
                "run_id": target_id,
                "live": live,
                "status": "steered" if live else "queued",
            }
        )
        return
    if live:
        print(f"Steered {target_id}")
    else:
        print(f"Queued for {target_id} (not running; delivered on its next turn)")


def _session(args: argparse.Namespace) -> None:
    fmt: OutputFormat = args.format
    root = runs_dir()
    if args.list:
        records = list_sessions(root, limit=args.limit)
        if fmt == "json":
            _emit_json({"sessions": [rec.to_dict() for rec in records]})
            return
        print(format_session_list(records))
        return
    try:
        run_dir = resolve_session(args.session_id, root=root)
        history = load_session_history(run_dir)
    except (FileNotFoundError, ValueError, OSError) as exc:
        _die(exc, output_format=fmt)
    if fmt == "json":
        _emit_json(history.to_dict())
        return
    print(format_session_history(history))


def _version(args: argparse.Namespace) -> None:
    if args.format == "json":
        _emit_json({"version": current_version()})
        return
    print(current_version())


def _resolve_task(parts: Sequence[str]) -> str:
    """Join task arguments, expanding ``@template`` or a sole Markdown task file."""
    if parts and parts[0].startswith("@") and TEMPLATE_NAME_RE.fullmatch(parts[0][1:]):
        return render_prompt(parts[0][1:], parts[1:])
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
