"""Stable high-level Python library API (v1) for embedding Rio.

Provides:
- ``run()`` and ``RunResult`` — launch an agent CLI headless with Rio's Small Python
  codemode MCP server, optional workspace snapshots, extensions, and ``compact`` or
  streaming ``json`` output.
- ``Session`` and ``exec_code()`` — run Small Python codemode with Plan 9 OAFS v1
  mounted at ``/``, returning structured ``CodeResult`` records.
- ``steer()`` and ``list_runs()`` — inspect and steer active Rio runs.
"""

from __future__ import annotations

import json
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from rio._util import (
    ensure_private_dir,
    stage_launch_files,
    state_dir,
    terminate_process_group,
)
from rio.agents import (
    AGENTS,
    AgentName,
    Launch,
    OutputFormat,
    Run,
    ThinkingLevel,
    resolve_launch,
    validate_agent_thinking,
    validate_output_format,
)
from rio.cmd import CmdManager
from rio.extensions.runtime import ExtensionRuntime, discover_extension_paths
from rio.extensions.types import AgentRunResult, ExtensionContext, RunUsage
from rio.hooks import HookConfig, install_hooks, load_hooks
from rio.inbox import (
    ActiveRun,
    EventInbox,
    EventKind,
    EventPriority,
    EventRecord,
    EventSource,
    list_active_runs,
    run_is_active,
    send_steering,
)
from rio.mcp_client import McpClient, McpServerConfig, load_servers, project_mcp_configs
from rio.mcp_skills import SkillCatalog
from rio.meter import Meter
from rio.net import NetManager, NetPolicy
from rio.sessions import (
    SessionRecord,
    append_session_event,
    load_session_history,
    resolve_session,
    utc_now_iso,
    validate_run_id,
    write_session_meta,
)
from rio.snapshots import RestoreResult, SnapshotError, SnapshotRecord, SnapshotStore
from rio.snapshots import load_snapshots_enabled as _load_snapshots_enabled
from rio.telemetry import TelemetryContext, TelemetrySpan, run_in_span, safe_span_attrs
from rio.tools import DEFAULT_TIMEOUT_S, MAX_TIMEOUT_S, CodeResult, timeout_ok
from rio.tools import exec_code as _exec_code_raw
from rio.verify import MAX_FIXES, feedback, run_verify
from rio.vfs import RioVfs
from rio.watchdog import STALL_EXIT_CODE, load_idle_s, watch

API_VERSION = 1


def runs_dir() -> Path:
    """Default directory where each run stores its output and agent configuration."""
    return state_dir() / "runs"


def parse_json_line(line: str) -> dict[str, Any]:
    """Parse one stdout line as a JSON object; wrap non-object text as ``rio.stdout``."""
    text = line.rstrip("\r\n")
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"type": "rio.stdout", "text": text}
    if isinstance(parsed, dict):
        return parsed
    return {"type": "rio.stdout", "text": text}


@dataclass
class RunResult:
    """Structured result of running an agent CLI via ``rio.run()``."""

    returncode: int
    run_id: str
    run_dir: Path
    agent: str
    model: str | None = None
    thinking: str | None = None
    output_format: OutputFormat = "compact"
    snapshot_id: str | None = None
    stdout: str = ""
    stderr: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)
    usage: RunUsage = field(default_factory=RunUsage)

    @property
    def ok(self) -> bool:
        """Return True if the agent CLI exited with status 0."""
        return self.returncode == 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize run metadata as a JSON-compatible dictionary."""
        return {
            "type": "rio.run",
            "run_id": self.run_id,
            "run_dir": str(self.run_dir),
            "agent": self.agent,
            "model": self.model,
            "thinking": self.thinking,
            "output_format": self.output_format,
            "returncode": self.returncode,
            "ok": self.ok,
            "snapshot_id": self.snapshot_id,
            "usage": self.usage.to_dict(),
        }


@dataclass
class _LaunchOutcome:
    returncode: int
    stdout: str = ""
    stderr: str = ""
    events: list[dict[str, Any]] = field(default_factory=list)


_Launcher = Callable[
    [
        Launch,
        Path,
        OutputFormat,
        bool,
        Callable[[str], None] | None,
        Callable[[dict[str, Any]], None] | None,
        threading.Event | None,
    ],
    _LaunchOutcome,
]


@contextmanager
def _exit_on_signals() -> Generator[None, None, None]:
    """Turn SIGTERM/SIGHUP into ``SystemExit`` on the main thread so ``finally`` restores files."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def _exit(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, _exit) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _watch_process_cancel(
    proc: subprocess.Popen[Any],
    cancel: threading.Event,
    finished: threading.Event,
    *,
    process_group: bool,
) -> None:
    while not finished.is_set():
        if cancel.wait(0.1):
            if not finished.is_set() and proc.poll() is None:
                if process_group:
                    terminate_process_group(proc)
                else:
                    with suppress(OSError):
                        proc.terminate()
            return


def launch_spec(
    spec: Launch,
    cwd: Path,
    *,
    output_format: OutputFormat = "compact",
    capture_output: bool = False,
    on_stdout: Callable[[str], None] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    cancel: threading.Event | None = None,
) -> _LaunchOutcome:
    """Write launch files, execute the agent CLI, and always restore replaced files."""
    stream_stdout = capture_output or on_stdout is not None or on_event is not None
    with _exit_on_signals(), stage_launch_files(spec.files, cwd=cwd):
        argv, env = resolve_launch(spec)
        if not stream_stdout:
            try:
                proc_raw: subprocess.Popen[bytes] = subprocess.Popen(argv, cwd=cwd, env=env)
            except FileNotFoundError:
                raise OSError(f"{spec.argv[0]} is not installed or not on PATH") from None
            finished = threading.Event()
            if cancel is not None:
                threading.Thread(
                    target=_watch_process_cancel,
                    args=(proc_raw, cancel, finished),
                    kwargs={"process_group": False},
                    name="rio-run-cancel",
                    daemon=True,
                ).start()
            try:
                return _LaunchOutcome(returncode=proc_raw.wait())
            finally:
                finished.set()
                if proc_raw.poll() is None:
                    proc_raw.terminate()
                    try:
                        proc_raw.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc_raw.kill()
                        proc_raw.wait()

        try:
            proc: subprocess.Popen[bytes] = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if capture_output else None,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise OSError(f"{spec.argv[0]} is not installed or not on PATH") from None

        finished = threading.Event()
        if cancel is not None:
            threading.Thread(
                target=_watch_process_cancel,
                args=(proc, cancel, finished),
                kwargs={"process_group": True},
                name="rio-run-cancel",
                daemon=True,
            ).start()

        stderr_parts: list[str] = []
        stderr_thread: threading.Thread | None = None
        if capture_output and proc.stderr is not None:

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                for chunk in proc.stderr:
                    stderr_parts.append(chunk.decode("utf-8", errors="replace"))

            stderr_thread = threading.Thread(
                target=_drain_stderr, name="rio-run-stderr", daemon=True
            )
            stderr_thread.start()

        stdout_parts: list[str] = []
        events: list[dict[str, Any]] = []
        try:
            assert proc.stdout is not None
            # Binary readline splits strictly on LF (0x0A), never on bare CR or U+2028/U+2029.
            for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", errors="replace")
                if capture_output:
                    stdout_parts.append(line)
                if on_stdout is not None:
                    on_stdout(line)
                if output_format == "json":
                    stripped = line.rstrip("\r\n")
                    if stripped:
                        event = parse_json_line(stripped)
                        if capture_output:
                            events.append(event)
                        if on_event is not None:
                            on_event(event)
            code = proc.wait()
        finally:
            finished.set()
            if proc.poll() is None:
                terminate_process_group(proc)
                with suppress(OSError):
                    proc.wait(timeout=5)
            if stderr_thread is not None:
                stderr_thread.join(timeout=5)

        return _LaunchOutcome(
            returncode=code,
            stdout="".join(stdout_parts),
            stderr="".join(stderr_parts),
            events=events,
        )


def _default_launcher(
    spec: Launch,
    cwd: Path,
    output_format: OutputFormat,
    capture_output: bool,
    on_stdout: Callable[[str], None] | None,
    on_event: Callable[[dict[str, Any]], None] | None,
    cancel: threading.Event | None,
) -> _LaunchOutcome:
    return launch_spec(
        spec,
        cwd,
        output_format=output_format,
        capture_output=capture_output,
        on_stdout=on_stdout,
        on_event=on_event,
        cancel=cancel,
    )


RESUMABLE_AGENTS: tuple[str, ...] = ("claude", "codex")


def resume_target(
    ref: str, *, agent: str | None = None, cwd: Path | str | None = None, root: Path | None = None
) -> SessionRecord:
    """Find the run ``ref`` names and check it can be resumed with ``agent`` in ``cwd``."""
    record = load_session_history(resolve_session(ref, root=root)).record
    if run_is_active(record.run_dir):
        raise ValueError(f"Run {record.run_id} is still running.")
    if record.agent not in RESUMABLE_AGENTS:
        raise ValueError(f"Rio cannot resume {record.agent or 'unknown'} runs.")
    if agent is not None and agent != record.agent:
        raise ValueError(f"Run {record.run_id} used {record.agent}, not {agent}.")
    if cwd is not None and Path(cwd).resolve() != Path(record.cwd).resolve():
        raise ValueError(f"Run {record.run_id} ran in {record.cwd}.")
    if record.resumable_session is None:
        raise ValueError(
            f"Run {record.run_id} has no {record.agent} session ID. Codex reports it only "
            "with --format json or the terminal UI."
        )
    return record


def run(
    task: str,
    *,
    agent: AgentName | str | None = None,
    model: str | None = None,
    thinking: ThinkingLevel | str | None = None,
    cwd: Path | str | None = None,
    output_format: OutputFormat = "compact",
    snapshot: bool = False,
    mcp_configs: Sequence[Path | str] = (),
    extensions: Sequence[Path | str] = (),
    extension_runtime: ExtensionRuntime | None = None,
    extension_flags: Mapping[str, bool | str] | None = None,
    append_system: str = "",
    capture_output: bool = True,
    on_stdout: Callable[[str], None] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    run_id: str | None = None,
    resume: str | None = None,
    verify: str | None = None,
    runs_root: Path | None = None,
    cancel: threading.Event | None = None,
    telemetry: TelemetryContext | None = None,
    _launcher: _Launcher | None = None,
) -> RunResult:
    """Run ``task`` with a headless agent CLI and Rio's Small Python codemode MCP server.

    By default ``capture_output=True`` captures stdout/stderr (and parsed JSON events
    when ``output_format="json"``) into the returned ``RunResult``. Pass
    ``capture_output=False`` to inherit stdio or stream via ``on_stdout`` / ``on_event``.
    ``resume`` names an earlier run (ID or unique prefix): ``task`` becomes the next
    message of that run's agent CLI session, in the same run dir, agent, and cwd.
    ``verify`` is a shell command that must pass before the run counts as done; on
    failure its output goes back to the agent, up to ``MAX_FIXES`` times.
    """
    if not isinstance(task, str) or not task.strip():
        raise ValueError("task must be a nonempty string.")
    root = runs_root if runs_root is not None else runs_dir()
    prior: SessionRecord | None = None
    if resume is not None:
        if run_id is not None:
            raise ValueError("Pass either resume or run_id, not both.")
        prior = resume_target(resume, agent=agent, cwd=cwd, root=root)
        cwd = prior.cwd
    agent = prior.agent if prior is not None else (agent or "claude")
    validate_agent_thinking(agent, thinking)
    fmt = validate_output_format(output_format)

    resolved_cwd = (Path(cwd) if cwd is not None else Path.cwd()).resolve()
    if not resolved_cwd.is_dir():
        raise FileNotFoundError(f"Working directory does not exist: {resolved_cwd}")

    ext_paths = [Path(p) for p in extensions]
    runtime = extension_runtime
    if runtime is None:
        discovered = discover_extension_paths(extra=ext_paths)
        if discovered:
            runtime = ExtensionRuntime()
            runtime.load_paths(discovered)
            ext_paths = discovered
    if runtime is not None and extension_flags:
        runtime.set_flag_values(dict(extension_flags))

    flag_values: dict[str, bool | str] = dict(extension_flags or {})
    resolved_mcp_configs = [Path(p).expanduser().resolve() for p in mcp_configs]
    configured_servers = load_servers(extra_configs=resolved_mcp_configs, cwd=resolved_cwd)
    ext_servers = runtime.mcp_servers() if runtime is not None else {}
    all_mcp_names = sorted(configured_servers.keys() | ext_servers.keys())
    direct_tools = [t["name"] for t in runtime.direct_mcp_tools()] if runtime is not None else []

    ensure_private_dir(root)
    if prior is not None:
        home = ensure_private_dir(prior.run_dir)
    else:
        resolved_run_id = validate_run_id(run_id) if run_id is not None else uuid.uuid4().hex
        home = ensure_private_dir(root / resolved_run_id)
    # Claude takes a session ID from Rio, so any run can be resumed; Codex reports its own.
    agent_session = (
        prior.resumable_session
        if prior is not None
        else (str(uuid.uuid4()) if agent == "claude" else None)
    )

    snap_store: SnapshotStore | None = None
    snap_id: str | None = None
    if snapshot or _load_snapshots_enabled():
        snap_store = SnapshotStore(resolved_cwd)
        snap_id = snap_store.create(label=f"run:{home.name}").snapshot_id

    started_at = utc_now_iso()
    started_mono = time.monotonic()
    with suppress(OSError):
        write_session_meta(
            home,
            SessionRecord(
                run_id=home.name,
                run_dir=home,
                task=task,
                agent=agent,
                model=model,
                thinking=thinking,
                cwd=str(resolved_cwd),
                status="running",
                snapshot_id=snap_id,
                started_at=started_at,
                agent_session_id=agent_session,
            ),
        )

    launcher = _launcher if _launcher is not None else _default_launcher

    def _run_sub_agent(
        *,
        task: str,
        agent: str = agent,
        model: str | None = model,
        cwd: Path = resolved_cwd,
        snapshot: bool = False,
        append_system: str = "",
        output_format: OutputFormat = fmt,
    ) -> AgentRunResult:
        sub = run(
            task,
            agent=agent,
            model=model,
            cwd=cwd,
            output_format=output_format,
            snapshot=snapshot,
            mcp_configs=resolved_mcp_configs,
            extensions=ext_paths,
            extension_runtime=runtime,
            extension_flags=flag_values,
            append_system=append_system,
            capture_output=capture_output,
            on_stdout=on_stdout,
            on_event=on_event,
            runs_root=root,
            cancel=cancel,
            _launcher=_launcher,
        )
        return AgentRunResult(
            returncode=sub.returncode, run_dir=sub.run_dir, snapshot_id=sub.snapshot_id
        )

    ext_ctx = (
        ExtensionContext(
            cwd=resolved_cwd,
            run_dir=home,
            run_id=home.name,
            mode="run",
            runtime=runtime,
            agent_runner=_run_sub_agent,
        )
        if runtime is not None
        else None
    )

    code = 0
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    all_events: list[dict[str, Any]] = []
    usage = RunUsage()
    meter = Meter()
    with suppress(OSError):
        meter.write(home)
    last_result_text = ""

    def _on_event_tracked(event: dict[str, Any]) -> None:
        nonlocal last_result_text
        usage.ingest_event(event)
        if meter.ingest_event(event):
            with suppress(OSError):
                meter.write(home)
        if event.get("type") == "result":
            for key in ("result", "response", "text"):
                val = event.get(key)
                if isinstance(val, str) and val.strip():
                    last_result_text = val
                    break
        elif event.get("event") == "result" and isinstance(event.get("result"), dict):
            res = event["result"]
            for key in ("response", "result", "text"):
                val = res.get(key)
                if isinstance(val, str) and val.strip():
                    last_result_text = val
                    break
        with suppress(OSError):
            append_session_event(home, event)
        if on_event is not None:
            on_event(event)

    effective_on_event = _on_event_tracked if fmt == "json" else on_event
    streams_stdout = capture_output or on_stdout is not None or effective_on_event is not None
    idle_s = load_idle_s()

    def _emit_rio_event(event: dict[str, Any]) -> None:
        if fmt != "json":
            return
        if capture_output:
            all_events.append(event)
        if effective_on_event is not None:
            effective_on_event(event)

    def _execute(span: TelemetrySpan) -> RunResult:
        nonlocal code, agent_session
        current_task = task
        iteration = 0
        resuming = prior is not None
        fixes = 0
        final_status = "error"
        final_returncode: int | None = None
        try:
            while True:
                spec_run = Run(
                    task=current_task,
                    cwd=resolved_cwd,
                    home=home,
                    model=model,
                    thinking=thinking,
                    output_format=fmt,
                    mcp_servers=all_mcp_names,
                    mcp_configs=list(resolved_mcp_configs),
                    extensions=list(ext_paths),
                    extension_flags=dict(flag_values),
                    direct_tools=direct_tools,
                    agent_session=agent_session,
                    resume=resuming,
                )
                if append_system:
                    spec_run = replace(
                        spec_run,
                        system_override=f"{spec_run.system.rstrip()}\n\n{append_system}",
                    )
                if runtime is not None and ext_ctx is not None:
                    spec_run = runtime.prepare_run(
                        spec_run, agent=agent, run_id=home.name, iteration=iteration, ctx=ext_ctx
                    )
                launch_arg = AGENTS[agent](spec_run)
                with watch(home, idle_s, cancel) as dog:
                    outcome = run_in_span(
                        span,
                        "rio.agent.launch",
                        lambda _s, _spec=launch_arg, _dog=dog: launcher(
                            _spec,
                            resolved_cwd,
                            fmt,
                            capture_output,
                            _dog.wrap(on_stdout) if streams_stdout else on_stdout,
                            effective_on_event,
                            _dog.stop,
                        ),
                        attributes={"agent": agent, "iteration": iteration, "format": fmt},
                    )
                code = outcome.returncode
                if dog.stalled:
                    code = STALL_EXIT_CODE
                    stderr_chunks.append(
                        f"rio: stopped {agent} after {idle_s}s without progress "
                        "(watchdog_idle_s in config.json)\n"
                    )
                if outcome.stdout:
                    stdout_chunks.append(outcome.stdout)
                if outcome.stderr:
                    stderr_chunks.append(outcome.stderr)
                if outcome.events:
                    all_events.extend(outcome.events)
                next_task = (
                    runtime.finish_run(
                        spec_run,
                        agent=agent,
                        run_id=home.name,
                        returncode=code,
                        cancelled=bool(cancel and cancel.is_set()) or dog.stalled,
                        iteration=iteration,
                        ctx=ext_ctx,
                    )
                    if runtime is not None and ext_ctx is not None
                    else None
                )
                resuming = False
                if code == 0 and next_task:
                    current_task = next_task
                    iteration += 1
                    if agent == "claude":
                        agent_session = str(uuid.uuid4())
                    continue
                if code == 0 and verify and not (cancel and cancel.is_set()):
                    checked = run_verify(
                        verify, resolved_cwd, home / "out" / f"verify-{fixes + 1}.txt"
                    )
                    _emit_rio_event(
                        {
                            "type": "rio.verify",
                            "command": verify,
                            "returncode": checked.returncode,
                            "fix": fixes,
                        }
                    )
                    if not checked.ok and fixes < MAX_FIXES:
                        fixes += 1
                        message = feedback(verify, checked, fixes)
                        if agent in RESUMABLE_AGENTS and usage.session_id and not agent_session:
                            agent_session = usage.session_id
                        resuming = agent in RESUMABLE_AGENTS and agent_session is not None
                        current_task = message if resuming else f"{task}\n\n{message}"
                        iteration += 1
                        continue
                    if not checked.ok:
                        code = 1
                        stderr_chunks.append(
                            f"rio: verify command failed after {MAX_FIXES} fixes "
                            f"(exit {checked.returncode}): {verify}\n"
                        )
                break
            final_returncode = code
            final_status = "done" if code == 0 else "error"
        except KeyboardInterrupt:
            final_returncode = 130
            final_status = "interrupted"
            raise
        finally:
            if snap_store is not None and snap_id is not None:
                with suppress(SnapshotError):
                    snap_store.finalize(snap_id)
            wall_s = max(0.0, time.monotonic() - started_mono)
            with suppress(OSError):
                write_session_meta(
                    home,
                    SessionRecord(
                        run_id=home.name,
                        run_dir=home,
                        task=task,
                        agent=agent,
                        model=model or usage.model,
                        thinking=thinking,
                        cwd=str(resolved_cwd),
                        status=final_status,
                        returncode=final_returncode,
                        snapshot_id=snap_id,
                        started_at=started_at,
                        finished_at=utc_now_iso(),
                        wall_duration_s=wall_s,
                        api_duration_s=usage.api_duration_s,
                        final_text=last_result_text
                        or ("".join(stdout_chunks) if fmt != "json" else ""),
                        stderr="".join(stderr_chunks),
                        usage=usage.to_dict(),
                        agent_session_id=agent_session,
                    ),
                )

        result = RunResult(
            returncode=code,
            run_id=home.name,
            run_dir=home,
            agent=agent,
            model=model,
            thinking=thinking,
            output_format=fmt,
            snapshot_id=snap_id,
            stdout="".join(stdout_chunks),
            stderr="".join(stderr_chunks),
            events=all_events,
            usage=usage,
        )
        safe_span_attrs(span, {"returncode": result.returncode, "ok": result.ok})
        return result

    return run_in_span(
        telemetry,
        "rio.run",
        _execute,
        attributes={
            "agent": agent,
            "model": model,
            "format": fmt,
            "run_id": home.name,
        },
    )


class Session:
    """Context-managed Small Python codemode session with Plan 9 OAFS v1 mounted at ``/``.

    Shares one ``CmdManager``, ``NetManager``, ``McpClient``, ``EventInbox``, and optional
    ``ExtensionRuntime`` across multiple ``exec()`` calls and closes all resources cleanly.
    """

    def __init__(
        self,
        cwd: Path | str | None = None,
        *,
        run_dir: Path | str | None = None,
        mcp_servers: Mapping[str, McpServerConfig] | None = None,
        mcp_configs: Sequence[Path | str] = (),
        net_policy: NetPolicy | None = None,
        extensions: ExtensionRuntime | None = None,
        hooks: HookConfig | None = None,
        skills_dirs: list[Path] | None = None,
        register_inbox: bool = False,
        telemetry: TelemetryContext | None = None,
    ) -> None:
        self.cwd = (Path(cwd) if cwd is not None else Path.cwd()).resolve()
        if not self.cwd.is_dir():
            raise FileNotFoundError(f"Working directory does not exist: {self.cwd}")

        self._tempdir: tempfile.TemporaryDirectory[str] | None = None
        if run_dir is None:
            self._tempdir = tempfile.TemporaryDirectory(prefix="rio-session-")
            self.run_dir = Path(self._tempdir.name).resolve()
        else:
            self.run_dir = Path(run_dir).resolve()
            ensure_private_dir(self.run_dir)

        self.out_dir = ensure_private_dir(self.run_dir / "out")
        self.run_id = self.run_dir.name
        self._call_count = 0
        self._lock = threading.Lock()
        self._closed = False
        self._telemetry = telemetry

        self.inbox = EventInbox(self.run_dir, self.cwd, register=register_inbox)
        hook_cfg = hooks if hooks is not None else load_hooks()
        rt = extensions
        if rt is None and hook_cfg.enabled:
            rt = ExtensionRuntime()
        if rt is not None and hook_cfg.enabled:
            install_hooks(rt, hook_cfg, self.cwd)
        self.extensions = rt
        self.ext_ctx: ExtensionContext | None = (
            ExtensionContext(
                cwd=self.cwd,
                run_dir=self.run_dir,
                run_id=self.run_id,
                mode="mcp",
                runtime=rt,
                inbox=self.inbox,
            )
            if rt is not None
            else None
        )

        merged_servers: dict[str, McpServerConfig] = {}
        if rt is not None:
            merged_servers.update(rt.mcp_servers())
        project_configs = project_mcp_configs(self.cwd, mcp_configs)
        if project_configs:
            merged_servers.update(load_servers(extra_configs=project_configs))
        if mcp_servers is not None:
            merged_servers.update(mcp_servers)

        self.mcp_client = McpClient(
            merged_servers,
            on_notification=self.inbox.push_mcp_notification,
            extensions=rt,
            ext_ctx=self.ext_ctx,
            cwd=self.cwd,
        )
        inbox = self.inbox
        self.cmd_manager = CmdManager(
            self.cwd,
            self.out_dir,
            extensions=rt,
            ext_ctx=self.ext_ctx,
            notify=lambda sender, body, data: inbox.push(
                source="system", kind="notify", sender=sender, body=body, data=data
            ),
            scratch_dir=self.run_dir / "scratch",
        )
        self.net_manager = NetManager(policy=net_policy)
        self.skills = SkillCatalog(self.cwd, roots=skills_dirs)
        self.vfs = RioVfs(
            self.cwd,
            self.mcp_client,
            self.cmd_manager,
            skills=self.skills,
            inbox=self.inbox,
            extensions=rt,
            ext_ctx=self.ext_ctx,
            net_manager=self.net_manager,
        )

    def exec(
        self,
        code: str,
        *,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        cancel: threading.Event | None = None,
    ) -> CodeResult:
        """Execute ``code`` in a fresh Small Python worker backed by this session's OAFS."""
        if self._closed:
            raise RuntimeError("Session is closed.")
        if not isinstance(code, str):
            raise TypeError("code must be a string.")
        if (
            not isinstance(timeout_s, int)
            or isinstance(timeout_s, bool)
            or not timeout_ok(timeout_s)
        ):
            raise ValueError(f"timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}.")
        with self._lock:
            self._call_count += 1
            call_num = self._call_count
            out_file = self.out_dir / f"{call_num:04d}.txt"

        def _do(span: TelemetrySpan) -> CodeResult:
            res = _exec_code_raw(
                code,
                timeout_s,
                self.cwd,
                out_file,
                vfs=self.vfs,
                mcp_client=self.mcp_client,
                cmd_manager=self.cmd_manager,
                inbox=self.inbox,
                extensions=self.extensions,
                ext_ctx=self.ext_ctx,
                cancel=cancel,
            )
            safe_span_attrs(span, {"returncode": res.returncode, "ok": res.ok})
            return res

        return run_in_span(
            self._telemetry,
            "rio.session.exec",
            _do,
            attributes={"run_id": self.run_id, "call_num": call_num, "timeout_s": timeout_s},
        )

    def steer(
        self,
        body: str,
        *,
        source: EventSource = "human",
        kind: EventKind = "steer",
        sender: str = "human",
        priority: EventPriority = "high",
        data: dict[str, Any] | None = None,
    ) -> EventRecord:
        """Push a steering or notification event into this session's inbox."""
        if self._closed:
            raise RuntimeError("Session is closed.")
        return self.inbox.push(
            source=source,
            kind=kind,
            sender=sender,
            body=body,
            priority=priority,
            data=data,
        )

    def create_snapshot(self, label: str = "") -> SnapshotRecord:
        """Capture a git-safe out-of-repo snapshot of ``self.cwd``."""
        return SnapshotStore(self.cwd).create(label=label)

    def restore_snapshot(self, snapshot_id: str, *, force: bool = False) -> RestoreResult:
        """Restore a previously captured workspace snapshot."""
        return SnapshotStore(self.cwd).restore(snapshot_id, force=force)

    def close(self) -> None:
        """Release all background commands, sockets, MCP servers, and temporary files."""
        if self._closed:
            return
        self._closed = True
        self.net_manager.close()
        self.cmd_manager.close()
        if self.extensions is not None:
            self.extensions.close_backend()
        self.mcp_client.close()
        self.inbox.close()
        if self._tempdir is not None:
            self._tempdir.cleanup()
            self._tempdir = None

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def exec_code(
    code: str,
    *,
    cwd: Path | str | None = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    out: Path | str | None = None,
    mcp_servers: Mapping[str, McpServerConfig] | None = None,
    net_policy: NetPolicy | None = None,
    extensions: ExtensionRuntime | None = None,
    cancel: threading.Event | None = None,
) -> CodeResult:
    """Run one Small Python codemode snippet with OAFS v1 mounted at ``/``."""
    resolved_cwd = (Path(cwd) if cwd is not None else Path.cwd()).resolve()
    if not resolved_cwd.is_dir():
        raise FileNotFoundError(f"Working directory does not exist: {resolved_cwd}")
    if out is not None:
        out_path = Path(out).resolve()
        if (
            not isinstance(timeout_s, int)
            or isinstance(timeout_s, bool)
            or not timeout_ok(timeout_s)
        ):
            raise ValueError(f"timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}.")
        with Session(
            resolved_cwd,
            mcp_servers=mcp_servers,
            net_policy=net_policy,
            extensions=extensions,
        ) as session:
            return _exec_code_raw(
                code,
                timeout_s,
                session.cwd,
                out_path,
                vfs=session.vfs,
                mcp_client=session.mcp_client,
                cmd_manager=session.cmd_manager,
                inbox=session.inbox,
                extensions=session.extensions,
                ext_ctx=session.ext_ctx,
                cancel=cancel,
            )
    with Session(
        resolved_cwd,
        mcp_servers=mcp_servers,
        net_policy=net_policy,
        extensions=extensions,
    ) as session:
        return session.exec(code, timeout_s=timeout_s, cancel=cancel)


def list_runs(*, runs_root: Path | None = None) -> list[ActiveRun]:
    """List currently active Rio runs."""
    return list_active_runs(runs_root if runs_root is not None else runs_dir())


def steer(
    run_id: str,
    body: str,
    *,
    source: EventSource = "human",
    kind: EventKind = "steer",
    sender: str = "human",
    priority: EventPriority = "high",
    data: dict[str, Any] | None = None,
    runs_root: Path | None = None,
) -> bool:
    """Send a steering or notification message to ``run_id``; returns True if run is live."""
    return send_steering(
        runs_root if runs_root is not None else runs_dir(),
        run_id,
        body,
        source=source,
        kind=kind,
        sender=sender,
        priority=priority,
        data=data,
    )
