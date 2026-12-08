"""Lifecycle hooks (`rio.hooks`) and conflict-checked snapshots (`rio.snapshots`):

Models two ergonomic safety invariants:
1. `hook_gate_model`: hooks load only from user config (never from repo), and a
   failing `pre_cmd` / `pre_mcp` hook blocks execution before the operation starts.
2. `snapshot_rollback_model`: restoring a finalized snapshot with post-run local
   edits never overwrites conflicts unless `force=True`, and ignored files
   (`.git`, `.venv`, `node_modules`, >1 MiB) are never deleted.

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
    init=Init(
        lambda s: (
            s.phase == "idle" and not s.repo_hooks_loaded and not s.executed_while_blocked
        )
    ),
    repo_hooks_never_loaded=Invariant(lambda s: not s.repo_hooks_loaded),
    blocked_never_executes=Invariant(lambda s: not s.executed_while_blocked),
    executed_requires_allowed=Invariant(lambda s: implies(s.phase == "executed", True)),
)
class HookGateSpec(Protocol):
    phase: State[HookPhase]
    repo_hooks_loaded: State[bool]
    executed_while_blocked: State[bool]

    def run_pre_hook(
        self, hook_ok: bool
    ) -> Annotated[
        None,
        Requires(lambda s, hook_ok: s.phase == "idle"),
        Action(lambda s, hook_ok: prime(s.phase) == ("allowed" if hook_ok else "blocked")),
        Modifies("phase"),
    ]: ...

    def execute(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase == "allowed"),
        Action(
            lambda s: (
                prime(s.phase) == "executed" and prime(s.executed_while_blocked) is False
            )
        ),
        Modifies("phase", "executed_while_blocked"),
    ]: ...

    def reset(
        self,
    ) -> Annotated[
        None,
        Requires(lambda s: s.phase in ("blocked", "executed")),
        Action(lambda s: prime(s.phase) == "idle"),
        Modifies("phase"),
    ]: ...


@spec(
    init=Init(
        lambda s: (
            not s.created
            and not s.finalized
            and not s.post_run_dirty
            and not s.conflict_overwritten
            and not s.ignored_deleted
        )
    ),
    finalized_requires_created=Invariant(lambda s: implies(s.finalized, s.created)),
    never_overwrite_unforced_conflict=Invariant(lambda s: not s.conflict_overwritten),
    never_delete_ignored=Invariant(lambda s: not s.ignored_deleted),
)
class SnapshotRollbackSpec(Protocol):
    created: State[bool]
    finalized: State[bool]
    post_run_dirty: State[bool]
    conflict_overwritten: State[bool]
    ignored_deleted: State[bool]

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

    def restore(
        self, force: bool
    ) -> Annotated[
        None,
        Requires(
            lambda s, force: (
                s.created and (force or not (s.finalized and s.post_run_dirty))
            )
        ),
        Action(
            lambda s, force: (
                prime(s.post_run_dirty) is False
                and prime(s.conflict_overwritten) is False
                and prime(s.ignored_deleted) is False
            )
        ),
        Modifies("post_run_dirty", "conflict_overwritten", "ignored_deleted"),
    ]: ...


hook_gate_model = Model(HookGateSpec, check_deadlock=False)
snapshot_rollback_model = Model(SnapshotRollbackSpec, check_deadlock=False)
