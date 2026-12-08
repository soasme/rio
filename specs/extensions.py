"""Extension runtime (`rio.extensions`): trust isolation, fail-closed guards, and bounded loops.

Models Rio's Extension API (v1) invariants:
- Untrusted repository extensions are never auto-loaded (`repo_ext_loaded == False`).
- Reserved `/rio/` namespaces (`fs`, `cmd`, `mcp`, `skills`, `inbox`, `ext`) cannot
  be overwritten by extensions (`reserved_overwritten == False`).
- `before_*` guard handlers fail closed: returning `block=True` or raising an error
  blocks execution (`executed_when_blocked == False`).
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
            not s.repo_ext_loaded
            and not s.reserved_overwritten
            and s.guard == "idle"
            and not s.executed_when_blocked
            and s.continuations == 0
            and s.shutdown_count == 0
        )
    ),
    no_repo_extensions=Invariant(lambda s: not s.repo_ext_loaded),
    reserved_vfs_safe=Invariant(lambda s: not s.reserved_overwritten),
    fail_closed_guards=Invariant(lambda s: not s.executed_when_blocked),
    bounded_continuations=Invariant(lambda s: s.continuations <= s.max_continuations),
    idempotent_shutdown=Invariant(lambda s: s.shutdown_count <= 1),
    no_exec_after_shutdown=Invariant(
        lambda s: implies(s.shutdown_count > 0, s.guard != "executed")
    ),
)
class ExtensionLifecycleSpec(Protocol):
    max_continuations: Constant[int]
    repo_ext_loaded: State[bool]
    reserved_overwritten: State[bool]
    guard: State[GuardState]
    executed_when_blocked: State[bool]
    continuations: State[int]
    shutdown_count: State[int]

    def evaluate_guard(
        self, ok: bool
    ) -> Annotated[
        None,
        Requires(lambda s, ok: s.shutdown_count == 0 and s.guard == "idle"),
        Action(lambda s, ok: prime(s.guard) == ("allowed" if ok else "blocked")),
        Modifies("guard"),
    ]: ...

    def execute_guarded(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.shutdown_count == 0 and s.guard == "allowed"),
        Action(lambda s: prime(s.guard) == "executed" and prime(s.executed_when_blocked) is False),
        Modifies("guard", "executed_when_blocked"),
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
                and prime(s.continuations)
                == (
                    s.continuations + 1
                    if wants_continue and s.continuations < s.max_continuations
                    else s.continuations
                )
            )
        ),
        Modifies("guard", "continuations"),
    ]: ...

    def shutdown(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.shutdown_count == 0),
        Action(lambda s: prime(s.shutdown_count) == 1 and prime(s.guard) == "idle"),
        Modifies("shutdown_count", "guard"),
    ]: ...


extension_lifecycle_model = Model(
    ExtensionLifecycleSpec,
    constants={"max_continuations": 2},
    check_deadlock=False,
)
