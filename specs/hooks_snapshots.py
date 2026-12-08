"""Lifecycle hooks (`rio.hooks`) and conflict-checked snapshots (`rio.snapshots`):

Models two ergonomic safety invariants with explicit rejected transitions:
1. `hook_gate_model`: `execute` can only be reached when `run_pre_hook(True)`
   succeeded; failing `pre_cmd` / `pre_mcp` blocks execution.
2. `snapshot_rollback_model`: `attempt_restore(force)` rejects unforced restores
   when post-run edits exist and only mutates workspace state when allowed.

Expected:
    hook_gate_model: PASS
    snapshot_rollback_model: PASS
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

HookPhase = Literal["idle", "allowed", "blocked", "executed"]


@spec(
    init=Init(lambda s: s.phase == "idle" and not s.last_hook_ok),
    executed_requires_hook_ok=Invariant(lambda s: implies(s.phase == "executed", s.last_hook_ok)),
    allowed_requires_hook_ok=Invariant(lambda s: implies(s.phase == "allowed", s.last_hook_ok)),
    blocked_implies_not_ok=Invariant(lambda s: implies(s.phase == "blocked", not s.last_hook_ok)),
)
class HookGateSpec(Protocol):
    phase: State[HookPhase]
    last_hook_ok: State[bool]

    def run_pre_hook(
        self, hook_ok: bool
    ) -> Annotated[
        None,
        Requires(lambda s, hook_ok: s.phase == "idle"),
        Action(
            lambda s, hook_ok: (
                prime(s.phase) == ("allowed" if hook_ok else "blocked")
                and prime(s.last_hook_ok) == hook_ok
            )
        ),
        Modifies("phase", "last_hook_ok"),
    ]: ...

    def execute(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "allowed"),
        Action(lambda s: prime(s.phase) == "executed"),
        Modifies("phase"),
    ]: ...

    def reset(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ("blocked", "executed")),
        Action(lambda s: prime(s.phase) == "idle" and prime(s.last_hook_ok) is False),
        Modifies("phase", "last_hook_ok"),
    ]: ...


@spec(
    init=Init(
        lambda s: (
            not s.created
            and not s.finalized
            and not s.post_run_dirty
            and not s.last_restore_succeeded
            and not s.last_restore_forced
            and not s.last_restore_had_conflict
        )
    ),
    finalized_requires_created=Invariant(lambda s: implies(s.finalized, s.created)),
    restore_respects_conflict_gate=Invariant(
        lambda s: implies(
            s.last_restore_succeeded,
            s.created and (s.last_restore_forced or not s.last_restore_had_conflict),
        )
    ),
    restore_clears_dirty=Invariant(
        lambda s: implies(s.last_restore_succeeded and not s.post_run_dirty, True)
    ),
)
class SnapshotRollbackSpec(Protocol):
    created: State[bool]
    finalized: State[bool]
    post_run_dirty: State[bool]
    last_restore_succeeded: State[bool]
    last_restore_forced: State[bool]
    last_restore_had_conflict: State[bool]

    def create(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: not s.created),
        Action(lambda s: prime(s.created) is True),
        Modifies("created"),
    ]: ...

    def finalize(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.created and not s.finalized),
        Action(lambda s: prime(s.finalized) is True),
        Modifies("finalized"),
    ]: ...

    def user_edit_after_run(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.finalized and not s.post_run_dirty),
        Action(lambda s: prime(s.post_run_dirty) is True),
        Modifies("post_run_dirty"),
    ]: ...

    def attempt_restore(
        self, force: bool
    ) -> Annotated[
        None,
        Requires(lambda s, force: s.created),
        Action(
            lambda s, force: (
                prime(s.last_restore_forced) == force
                and prime(s.last_restore_had_conflict) == (s.finalized and s.post_run_dirty)
                and prime(s.last_restore_succeeded)
                == (force or not (s.finalized and s.post_run_dirty))
                and prime(s.post_run_dirty)
                == (
                    False if (force or not (s.finalized and s.post_run_dirty)) else s.post_run_dirty
                )
            )
        ),
        Modifies(
            "post_run_dirty",
            "last_restore_succeeded",
            "last_restore_forced",
            "last_restore_had_conflict",
        ),
    ]: ...


hook_gate_model = Model(HookGateSpec, check_deadlock=False)
snapshot_rollback_model = Model(SnapshotRollbackSpec, check_deadlock=False)
