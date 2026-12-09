"""Out-of-repo, git-safe workspace snapshots with conflict-checked rollback.

Snapshots live in a bare git object store under ``~/.rio/snapshots/<hash>/``
and never touch the project's ``.git/`` directory. Every git command runs with
``core.fsmonitor=false``, ``core.hooksPath=/dev/null``, and isolated config so
untrusted repository settings cannot execute code.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import subprocess
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rio._util import (
    assert_no_symlink_escape,
    ensure_private_dir,
    load_user_config,
    write_private_bytes,
)

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".obj",
        ".worktrees",
        ".tox",
        "dist",
        "build",
    }
)
MAX_SNAPSHOT_FILE_BYTES = 1_048_576  # 1 MiB
_GIT_SAFE_FLAGS = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.autocrlf=false",
)


class SnapshotError(RuntimeError):
    """Raised when snapshot storage or git operations fail."""


class SnapshotConflictError(SnapshotError):
    """Raised when restoring would overwrite post-run workspace edits."""

    def __init__(self, conflicts: list[str]) -> None:
        self.conflicts = conflicts
        joined = ", ".join(conflicts[:10])
        suffix = f" (+{len(conflicts) - 10} more)" if len(conflicts) > 10 else ""
        super().__init__(
            f"Refusing to overwrite modified files ({joined}{suffix}); pass --force to override."
        )


@dataclass
class SnapshotRecord:
    """Metadata for one workspace snapshot."""

    snapshot_id: str
    tree: str
    created_at: str
    cwd: str
    post_tree: str | None = None
    label: str = ""

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SnapshotRecord:
        return cls(
            snapshot_id=str(data["snapshot_id"]),
            tree=str(data["tree"]),
            created_at=str(data["created_at"]),
            cwd=str(data["cwd"]),
            post_tree=data.get("post_tree"),
            label=str(data.get("label", "")),
        )


@dataclass
class RestoreResult:
    """Files updated and removed by a snapshot restore."""

    snapshot_id: str
    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def load_snapshots_enabled(home: Path | None = None) -> bool:
    """Read optional ``snapshots`` boolean from ``~/.rio/config.json``; never from a repo."""
    return load_user_config(home).get("snapshots") is True


def workspace_key(cwd: Path) -> str:
    """Stable short hash identifying one resolved workspace directory."""
    return hashlib.sha256(str(cwd.resolve()).encode("utf-8")).hexdigest()[:16]


def _eligible_files(cwd: Path) -> list[str]:
    """Return sorted relative POSIX paths eligible for snapshotting."""
    eligible: list[str] = []
    for dirpath, dirnames, filenames in os.walk(cwd, followlinks=False):
        current_dir = Path(dirpath)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in IGNORED_DIRS and not (current_dir / d).is_symlink()
        ]
        for filename in sorted(filenames):
            full = current_dir / filename
            if full.is_symlink():
                continue
            try:
                stat = full.lstat()
            except OSError:
                continue
            if not os.path.isfile(full) or stat.st_size > MAX_SNAPSHOT_FILE_BYTES:
                continue
            eligible.append(full.relative_to(cwd).as_posix())
    return eligible


class SnapshotStore:
    """Out-of-repo bare-git snapshot store for one workspace directory."""

    def __init__(self, cwd: Path, *, root: Path | None = None) -> None:
        self.cwd = cwd.resolve()
        base = (root or (Path.home() / ".rio" / "snapshots")).resolve()
        self.store_dir = base / workspace_key(self.cwd)
        self.repo_dir = self.store_dir / "repo.git"
        self.meta_path = self.store_dir / "index.json"

    def _git_env(
        self, index_file: Path | None = None, *, bare_init: bool = False
    ) -> dict[str, str]:
        env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            # Workspace file names are data: never expand globs or :(magic) pathspecs.
            "GIT_LITERAL_PATHSPECS": "1",
        }
        if not bare_init:
            env["GIT_DIR"] = str(self.repo_dir)
            env["GIT_WORK_TREE"] = str(self.cwd)
        else:
            env.pop("GIT_DIR", None)
            env.pop("GIT_WORK_TREE", None)
        if index_file is not None:
            env["GIT_INDEX_FILE"] = str(index_file)
        return env

    def _git(
        self,
        args: builtins.list[str],
        *,
        index_file: Path | None = None,
        input_bytes: bytes | None = None,
        bare_init: bool = False,
    ) -> bytes:
        try:
            proc = subprocess.run(
                ["git", *_GIT_SAFE_FLAGS, *args],
                cwd=self.store_dir if bare_init else self.cwd,
                env=self._git_env(index_file, bare_init=bare_init),
                input=input_bytes,
                capture_output=True,
                check=False,
            )
        except FileNotFoundError:
            raise SnapshotError("git is not installed or not on PATH") from None
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise SnapshotError(f"git {' '.join(args[:2])} failed: {err}")
        return proc.stdout

    def _ensure_repo(self) -> None:
        if not (self.repo_dir / "HEAD").is_file():
            ensure_private_dir(self.store_dir.parent)
            ensure_private_dir(self.store_dir)
            self._git(["init", "--bare", "--quiet", str(self.repo_dir)], bare_init=True)
            ensure_private_dir(self.repo_dir)

    def _write_tree(self) -> str:
        self._ensure_repo()
        files = _eligible_files(self.cwd)
        with tempfile.TemporaryDirectory(prefix="rio-snap-idx-") as tmp:
            index_file = Path(tmp) / "index"
            if files:
                payload = b"\x00".join(p.encode("utf-8") for p in files) + b"\x00"
                self._git(
                    ["add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"],
                    index_file=index_file,
                    input_bytes=payload,
                )
            return self._git(["write-tree"], index_file=index_file).decode("ascii").strip()

    def _ls_tree(self, tree: str) -> dict[str, tuple[str, str]]:
        """Return ``{rel_posix_path: (mode, blob_sha)}`` for ``tree``."""
        raw = self._git(["ls-tree", "-r", "-z", tree])
        entries: dict[str, tuple[str, str]] = {}
        for item in raw.split(b"\x00"):
            if not item:
                continue
            header, _, path_bytes = item.partition(b"\t")
            parts = header.decode("ascii").split()
            if len(parts) == 3 and parts[1] == "blob":
                entries[path_bytes.decode("utf-8")] = (parts[0], parts[2])
        return entries

    def _load_records(self) -> builtins.list[SnapshotRecord]:
        if not self.meta_path.is_file():
            return []
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, list):
            return []
        return [SnapshotRecord.from_dict(item) for item in raw if isinstance(item, dict)]

    def _save_records(self, records: builtins.list[SnapshotRecord]) -> None:
        ensure_private_dir(self.store_dir.parent)
        ensure_private_dir(self.store_dir)
        text = json.dumps([asdict(r) for r in records], indent=2) + "\n"
        write_private_bytes(self.meta_path, text.encode("utf-8"), mode=0o600)

    def create(self, *, label: str = "") -> SnapshotRecord:
        """Capture current eligible workspace files as a new snapshot."""
        tree = self._write_tree()
        now = datetime.now(UTC)
        snap_id = f"{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        record = SnapshotRecord(
            snapshot_id=snap_id,
            tree=tree,
            created_at=now.isoformat(),
            label=label,
            cwd=str(self.cwd),
        )
        records = self._load_records()
        records.append(record)
        self._save_records(records)
        return record

    def finalize(self, snapshot_id: str) -> SnapshotRecord:
        """Record the post-run workspace tree so later rollbacks detect user edits."""
        records = self._load_records()
        for record in records:
            if record.snapshot_id == snapshot_id:
                record.post_tree = self._write_tree()
                self._save_records(records)
                return record
        raise SnapshotError(f"Unknown snapshot: {snapshot_id}")

    def list(self) -> builtins.list[SnapshotRecord]:
        """List snapshots recorded for this workspace (oldest first)."""
        return self._load_records()

    def get(self, snapshot_id: str) -> SnapshotRecord | None:
        """Look up one snapshot by ID."""
        for record in self._load_records():
            if record.snapshot_id == snapshot_id:
                return record
        return None

    def restore(self, snapshot_id: str, *, force: bool = False) -> RestoreResult:
        """Restore workspace files to ``snapshot_id`` with post-run conflict detection."""
        record = self.get(snapshot_id)
        if record is None:
            raise SnapshotError(f"Unknown snapshot: {snapshot_id}")
        current_tree = self._write_tree()
        target = self._ls_tree(record.tree)
        current = self._ls_tree(current_tree)
        if not force and record.post_tree is not None:
            expected = self._ls_tree(record.post_tree)
            all_paths = sorted(target.keys() | current.keys() | expected.keys())
            conflicts = [
                path
                for path in all_paths
                if (
                    current.get(path) != expected.get(path)
                    and current.get(path) != target.get(path)
                )
                or (self.cwd / path).is_symlink()
            ]
            if conflicts:
                raise SnapshotConflictError(conflicts)

        removed: list[str] = []
        for path in sorted(current.keys() - target.keys()):
            full = self.cwd / path
            try:
                assert_no_symlink_escape(full, self.cwd, allow_leaf_symlink=True)
            except OSError as exc:
                raise SnapshotError(str(exc)) from None
            full.unlink(missing_ok=True)
            removed.append(path)
            parent = full.parent
            while parent != self.cwd:
                if parent.is_symlink():
                    break
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent

        restored: list[str] = []
        for path, (mode, blob_sha) in sorted(target.items()):
            full = self.cwd / path
            if current.get(path) == (mode, blob_sha) and not full.is_symlink():
                continue
            try:
                assert_no_symlink_escape(full, self.cwd, allow_leaf_symlink=True)
            except OSError as exc:
                raise SnapshotError(str(exc)) from None
            data = self._git(["cat-file", "blob", blob_sha])
            full.parent.mkdir(parents=True, exist_ok=True)
            if full.is_symlink():
                full.unlink()
            file_mode = 0o755 if mode == "100755" else 0o644
            write_private_bytes(full, data, mode=file_mode)
            restored.append(path)

        return RestoreResult(snapshot_id=snapshot_id, restored=restored, removed=removed)
