"""Extension ExecutionBackend isolation and lifecycle invariants.

Models an OAFS runtime with an optional extension-provided `ExecutionBackend`:
- When a workspace backend is registered, Small Python never mounts the host cwd.
- `before_cmd` guards run before `backend.cmd.start` (fail-closed).
- `backend.close()` executes at most once on session shutdown (idempotent).

Expected:
    backend_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Init,
    Invariant,
    Model,
    Modifies,
    Requires,
    State,
    implies,
    prime,
    spec,
)

Phase = Literal["setup", "running", "closed"]


@spec(
    init=Init(
        lambda s: (
            s.phase == "setup"
            and not s.has_ws_backend
            and not s.has_cmd_backend
            and not s.host_cwd_mounted
            and s.cmd_guard_blocked == 0
            and s.backend_cmds_started == 0
            and s.backend_closes == 0
        )
    ),
    ws_backend_never_mounts_host=Invariant(
        lambda s: implies(s.has_ws_backend, not s.host_cwd_mounted)
    ),
    close_at_most_once=Invariant(lambda s: s.backend_closes <= 1),
    no_backend_close_before_shutdown=Invariant(
        lambda s: implies(s.phase != "closed", s.backend_closes == 0)
    ),
    bounded_cmds=Invariant(lambda s: s.backend_cmds_started <= 2 and s.cmd_guard_blocked <= 2),
)
class ExecutionBackendLifecycle(Protocol):
    phase: State[Phase]
    has_ws_backend: State[bool]
    has_cmd_backend: State[bool]
    host_cwd_mounted: State[bool]
    cmd_guard_blocked: State[int]
    backend_cmds_started: State[int]
    backend_closes: State[int]

    def register_backend(
        self, ws: bool, cmd: bool
    ) -> Annotated[
        None,
        Requires(lambda s, ws, cmd: s.phase == "setup" and (ws or cmd)),
        Action(
            lambda s, ws, cmd: prime(s.has_ws_backend) == ws and prime(s.has_cmd_backend) == cmd
        ),
        Modifies("has_ws_backend", "has_cmd_backend"),
    ]: ...

    def start_python(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "setup"),
        Action(
            lambda s: (
                prime(s.phase) == "running" and prime(s.host_cwd_mounted) == (not s.has_ws_backend)
            )
        ),
        Modifies("phase", "host_cwd_mounted"),
    ]: ...

    def exec_cmd(
        self, guard_allows: bool
    ) -> Annotated[
        None,
        Requires(
            lambda s, guard_allows: (
                s.phase == "running"
                and s.has_cmd_backend
                and s.backend_cmds_started < 2
                and s.cmd_guard_blocked < 2
            )
        ),
        Action(
            lambda s, guard_allows: (
                (
                    prime(s.backend_cmds_started) == s.backend_cmds_started + 1
                    and prime(s.cmd_guard_blocked) == s.cmd_guard_blocked
                )
                if guard_allows
                else (
                    prime(s.backend_cmds_started) == s.backend_cmds_started
                    and prime(s.cmd_guard_blocked) == s.cmd_guard_blocked + 1
                )
            )
        ),
        Modifies("backend_cmds_started", "cmd_guard_blocked"),
    ]: ...

    def shutdown(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ("running", "closed")),
        Action(
            lambda s: (
                prime(s.phase) == "closed"
                and prime(s.host_cwd_mounted) == False  # noqa: E712
                and prime(s.backend_closes) == (1 if (s.has_ws_backend or s.has_cmd_backend) else 0)
            )
        ),
        Modifies("phase", "host_cwd_mounted", "backend_closes"),
    ]: ...


backend_model = Model(
    ExecutionBackendLifecycle,
    domains={bool: (False, True)},
    check_deadlock=False,
)
