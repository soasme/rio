"""Extension runtime (`rio.extensions`): trust isolation, fail-closed guards, and bounded loops.

Models Rio's Extension API (v1) invariants including rejected transitions:
- Reserved OAFS namespaces (`fs`, `dev`, `env`, `cmd`, `proc`, `net`, `srv`,
  `mnt`, `doc`, `mcp`, `skills`, `inbox`, `ext`) cannot be overwritten by extensions.
- `before_*` guard handlers fail closed: returning `block=True` or raising an error
  blocks execution (`guard == "executed"` requires `last_guard_ok`).
- `run_end` workflow continuations are strictly bounded (`continuations <= max_continuations`).
- Closing the session runs idempotent shutdown (`shutdown_count <= 1`).

Expected:
    extension_lifecycle_model: PASS
"""

from __future__ import annotations

from typing import Annotated, Literal, Protocol

from temporal_typing import (
    Action,
    Constant,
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

GuardState = Literal["idle", "allowed", "blocked", "executed"]


@spec(
    init=Init(
        lambda s: (
            not s.last_mount_reserved
            and not s.last_mount_accepted
            and s.guard == "idle"
            and not s.last_guard_ok
            and s.continuations == 0
            and s.shutdown_count == 0
        )
    ),
    reserved_vfs_safe=Invariant(
        lambda s: implies(s.last_mount_accepted, not s.last_mount_reserved)
    ),
    fail_closed_guards=Invariant(lambda s: implies(s.guard == "executed", s.last_guard_ok)),
    bounded_continuations=Invariant(lambda s: s.continuations <= s.max_continuations),
    idempotent_shutdown=Invariant(lambda s: s.shutdown_count <= 1),
    no_exec_after_shutdown=Invariant(
        lambda s: implies(s.shutdown_count > 0, s.guard != "executed")
    ),
)
class ExtensionLifecycleSpec(Protocol):
    max_continuations: Constant[int]
    last_mount_reserved: State[bool]
    last_mount_accepted: State[bool]
    guard: State[GuardState]
    last_guard_ok: State[bool]
    continuations: State[int]
    shutdown_count: State[int]

    def attempt_mount_vfs(
        self, reserved: bool
    ) -> Annotated[
        None,
        Requires(lambda s, reserved: s.shutdown_count == 0),
        Action(
            lambda s, reserved: (
                prime(s.last_mount_reserved) == reserved
                and prime(s.last_mount_accepted) == (not reserved)
            )
        ),
        Modifies("last_mount_reserved", "last_mount_accepted"),
    ]: ...

    def evaluate_guard(
        self, ok: bool
    ) -> Annotated[
        None,
        Requires(lambda s, ok: s.shutdown_count == 0 and s.guard == "idle"),
        Action(
            lambda s, ok: (
                prime(s.guard) == ("allowed" if ok else "blocked") and prime(s.last_guard_ok) == ok
            )
        ),
        Modifies("guard", "last_guard_ok"),
    ]: ...

    def execute_guarded(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.shutdown_count == 0 and s.guard == "allowed"),
        Action(lambda s: prime(s.guard) == "executed"),
        Modifies("guard"),
    ]: ...

    def finish_step(
        self, wants_continue: bool
    ) -> Annotated[
        None,
        Requires(
            lambda s, wants_continue: s.shutdown_count == 0 and s.guard in ("blocked", "executed")
        ),
        Action(
            lambda s, wants_continue: (
                prime(s.guard) == "idle"
                and prime(s.last_guard_ok) is False
                and prime(s.continuations)
                == (
                    s.continuations + 1
                    if wants_continue and s.continuations < s.max_continuations
                    else s.continuations
                )
            )
        ),
        Modifies("guard", "last_guard_ok", "continuations"),
    ]: ...

    def shutdown(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.shutdown_count == 0),
        Action(
            lambda s: (
                prime(s.shutdown_count) == 1
                and prime(s.guard) == "idle"
                and prime(s.last_guard_ok) is False
            )
        ),
        Modifies("shutdown_count", "guard", "last_guard_ok"),
    ]: ...


extension_lifecycle_model = Model(
    ExtensionLifecycleSpec,
    constants={"max_continuations": 2},
    check_deadlock=False,
)
