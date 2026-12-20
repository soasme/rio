"""One codemode tool call: `rio.tools.run_code` runs Small Python with four small modules.

A fresh Small Python runtime starts with `std=False`, mounts `cwd` and a
per-call `/tmp` scratch directory before executing code, advances until exit,
timeout, cancellation, or worker error, and always closes the worker and deletes `/tmp`.
The `json`, `os`, `os.path`, and `sys` modules reach files only through the same
checked `open()` and listing functions, so they add no mount or host access.
Blocking OAFS reads (`/cmd/n/wait`, `/mnt/inbox`, `/net`
`listen`/`data`) share the call's deadline, so a blocked read never outlives `timeout_s`.

Expected:
    codemode_call_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Constant,
    Fairness,
    Init,
    Invariant,
    Model,
    Modifies,
    Property,
    Requires,
    State,
    eventually,
    implies,
    prime,
    spec,
    weak_fairness,
)

Phase = Literal["mounting", "running", "exited", "killed", "cancelled", "worker_error"]
TERMINAL = ("exited", "killed", "cancelled", "worker_error")


@spec(
    init=Init(
        lambda s: (
            s.phase == "mounting"
            and s.elapsed == 0
            and s.worker_alive
            and s.tmp_exists
            and not s.mounted
            and not s.std_enabled
            and not s.blocked
        )
    ),
    no_stdlib=Invariant(lambda s: not s.std_enabled),
    mounts_before_exec=Invariant(lambda s: implies(s.phase != "mounting", s.mounted)),
    bounded_elapsed=Invariant(lambda s: 0 <= s.elapsed <= s.timeout),
    killed_at_timeout=Invariant(lambda s: implies(s.phase == "killed", s.elapsed == s.timeout)),
    cleanup_after_call=Invariant(
        lambda s: implies(s.phase in TERMINAL, not s.worker_alive and not s.tmp_exists)
    ),
    blocked_only_while_running=Invariant(lambda s: implies(s.blocked, s.phase == "running")),
    fair=Fairness(
        lambda s: (
            weak_fairness(s.mount_and_exec())
            and weak_fairness(s.tick())
            and weak_fairness(s.kill())
        )
    ),
    call_ends=Property(lambda s: eventually(s.phase in TERMINAL)),
)
class CodemodeCall(Protocol):
    timeout: Constant[int]
    phase: State[Phase]
    elapsed: State[int]
    worker_alive: State[bool]
    tmp_exists: State[bool]
    mounted: State[bool]
    std_enabled: State[bool]
    blocked: State[bool]

    def mount_and_exec(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "mounting" and not s.mounted),
        Action(lambda s: prime(s.mounted) is True and prime(s.phase) == "running"),
        Modifies("mounted", "phase"),
    ]: ...

    def tick(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.elapsed < s.timeout),
        Action(lambda s: prime(s.elapsed) == s.elapsed + 1),
        Modifies("elapsed"),
    ]: ...

    def block_on_vfs(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and not s.blocked and s.elapsed < s.timeout),
        Action(lambda s: prime(s.blocked) is True),
        Modifies("blocked"),
    ]: ...

    def vfs_returns(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.blocked),
        Action(lambda s: prime(s.blocked) is False),
        Modifies("blocked"),
    ]: ...

    def finish(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and not s.blocked and s.elapsed < s.timeout),
        Action(
            lambda s: (
                prime(s.phase) == "exited"
                and prime(s.worker_alive) is False
                and prime(s.tmp_exists) is False
            )
        ),
        Modifies("phase", "worker_alive", "tmp_exists"),
    ]: ...

    def kill(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running" and s.elapsed == s.timeout),
        Action(
            lambda s: (
                prime(s.phase) == "killed"
                and prime(s.worker_alive) is False
                and prime(s.tmp_exists) is False
                and prime(s.blocked) is False
            )
        ),
        Modifies("phase", "worker_alive", "tmp_exists", "blocked"),
    ]: ...

    def cancel(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running"),
        Action(
            lambda s: (
                prime(s.phase) == "cancelled"
                and prime(s.worker_alive) is False
                and prime(s.tmp_exists) is False
                and prime(s.blocked) is False
            )
        ),
        Modifies("phase", "worker_alive", "tmp_exists", "blocked"),
    ]: ...

    def crash(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "running"),
        Action(
            lambda s: (
                prime(s.phase) == "worker_error"
                and prime(s.worker_alive) is False
                and prime(s.tmp_exists) is False
                and prime(s.blocked) is False
            )
        ),
        Modifies("phase", "worker_alive", "tmp_exists", "blocked"),
    ]: ...


codemode_call_model = Model(CodemodeCall, constants={"timeout": 3}, check_deadlock=False)
