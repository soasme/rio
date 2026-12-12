"""Out-of-repo, git-safe workspace snapshots with conflict-checked rollback.

Snapshots live as refs in a bare git store under ``<state dir>/snapshots/<hash>/``
and never touch the project's ``.git/`` directory. The workspace's ``.gitignore``
files decide which files are captured. Every git command runs with
``core.fsmonitor=false``, ``core.hooksPath=/dev/null``, and isolated config so
untrusted repository settings cannot execute code.
"""

from __future__ import annotations

import builtins
import contextlib
import hashlib
import os
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from rio._util import (
    assert_no_symlink_escape,
    ensure_private_dir,
    load_user_config,
    state_dir,
    write_private_bytes,
)

MAX_SNAPSHOT_FILE_BYTES = 1_048_576  # 1 MiB
MAX_SNAPSHOTS = 50  # newest snapshots kept per workspace
# git's well-known empty tree, used as the attribute source so no .gitattributes apply.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Dependency and cache dirs excluded even without a .gitignore; they can hold 100k+ files.
DEFAULT_EXCLUDES = (
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
)
_REF_PREFIX = "refs/rio/snapshots/"
_GIT_SAFE_FLAGS = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.autocrlf=false",
    "-c",
    "core.excludesFile=/dev/null",
    "-c",
    "gc.autoDetach=false",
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


@dataclass
class RestoreResult:
    """Files updated and removed by a snapshot restore."""

    snapshot_id: str
    restored: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


@dataclass
class _SnapshotRef:
    """One ``refs/rio/snapshots/<id>`` ref as read by ``git for-each-ref``."""

    snapshot_id: str
    commit: str
    parent: str
    tree: str
    author_date: str
    label: str


def load_snapshots_enabled(home: Path | None = None) -> bool:
    """Read optional ``snapshots`` boolean from ``~/.config/rio/config.json``; never from a repo."""
    return load_user_config(home).get("snapshots") is True


def workspace_key(cwd: Path) -> str:
    """Stable short hash identifying one resolved workspace directory."""
    return hashlib.sha256(str(cwd.resolve()).encode("utf-8")).hexdigest()[:16]


class SnapshotStore:
    """Out-of-repo bare-git snapshot store for one workspace directory.

    Each snapshot is a ref ``refs/rio/snapshots/<id>``. It points at a root commit of
    the pre-run tree; ``finalize`` moves it to a child commit holding the post-run tree.
    The commit subject is the label and the author date is the creation time.
    """

    def __init__(self, cwd: Path, *, root: Path | None = None) -> None:
        self.cwd = cwd.resolve()
        base = (root or (state_dir() / "snapshots")).resolve()
        self.store_dir = base / workspace_key(self.cwd)
        self.repo_dir = self.store_dir / "repo.git"

    def _git_env(
        self,
        index_file: Path | None = None,
        *,
        bare_init: bool = False,
        author_date: str | None = None,
    ) -> dict[str, str]:
        env = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            # Workspace file names are data: never expand globs or :(magic) pathspecs.
            "GIT_LITERAL_PATHSPECS": "1",
            # Store bytes exactly: read .gitattributes from the empty tree, so no eol/text or
            # filter attributes rewrite files (git >= 2.40; older git ignores this variable).
            "GIT_ATTR_SOURCE": EMPTY_TREE,
            "GIT_AUTHOR_NAME": "rio",
            "GIT_AUTHOR_EMAIL": "rio@localhost",
            "GIT_COMMITTER_NAME": "rio",
            "GIT_COMMITTER_EMAIL": "rio@localhost",
        }
        if not bare_init:
            env["GIT_DIR"] = str(self.repo_dir)
            env["GIT_WORK_TREE"] = str(self.cwd)
        else:
            env.pop("GIT_DIR", None)
            env.pop("GIT_WORK_TREE", None)
        if index_file is not None:
            env["GIT_INDEX_FILE"] = str(index_file)
        if author_date is not None:
            env["GIT_AUTHOR_DATE"] = author_date
        return env

    def _git(
        self,
        args: builtins.list[str],
        *,
        index_file: Path | None = None,
        input_bytes: bytes | None = None,
        bare_init: bool = False,
        author_date: str | None = None,
    ) -> bytes:
        try:
            proc = subprocess.run(
                ["git", *_GIT_SAFE_FLAGS, *args],
                cwd=self.store_dir if bare_init else self.cwd,
                env=self._git_env(index_file, bare_init=bare_init, author_date=author_date),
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
            try:
                self._git(["init", "--bare", "--quiet", str(self.repo_dir)], bare_init=True)
            except SnapshotError:
                # A concurrent store may have initialised the repo first.
                if not (self.repo_dir / "HEAD").is_file():
                    raise
            ensure_private_dir(self.repo_dir)

    def _eligible_files(self, index_file: Path) -> builtins.list[str]:
        """Workspace files not git-ignored or in ``DEFAULT_EXCLUDES``, minus symlinks and big files.

        Git never lists ``.git`` itself, and lists nested repositories as ``dir/``.
        """
        raw = self._git(
            [
                "ls-files",
                "-z",
                "--others",
                "--exclude-standard",
                *(f"--exclude={d}/" for d in DEFAULT_EXCLUDES),
            ],
            index_file=index_file,
        )
        eligible: list[str] = []
        for item in raw.split(b"\x00"):
            if not item or item.endswith(b"/"):
                continue
            rel = item.decode("utf-8")
            try:
                st = (self.cwd / rel).lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size <= MAX_SNAPSHOT_FILE_BYTES:
                eligible.append(rel)
        return eligible

    def _write_tree(self) -> str:
        self._ensure_repo()
        with tempfile.TemporaryDirectory(prefix="rio-snap-idx-") as tmp:
            index_file = Path(tmp) / "index"
            files = self._eligible_files(index_file)
            if files:
                payload = b"\x00".join(p.encode("utf-8") for p in files) + b"\x00"
                self._git(
                    ["add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul"],
                    index_file=index_file,
                    input_bytes=payload,
                )
            return self._git(["write-tree"], index_file=index_file).decode("ascii").strip()

    def _commit(self, tree: str, label: str, author_date: str, parent: str = "") -> str:
        args = ["commit-tree", tree, *(["-p", parent] if parent else [])]
        out = self._git(args, input_bytes=label.encode("utf-8"), author_date=author_date)
        return out.decode("ascii").strip()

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

    def _refs(self) -> builtins.list[_SnapshotRef]:
        """Snapshot refs, oldest first (IDs start with a fixed-width timestamp)."""
        if not (self.repo_dir / "HEAD").is_file():
            return []
        fmt = "%00".join(
            [
                "%(refname:lstrip=3)",
                "%(objectname)",
                "%(parent)",
                "%(tree)",
                "%(authordate:raw)",
                "%(contents:subject)",
            ]
        )
        raw = self._git(["for-each-ref", "--sort=refname", f"--format={fmt}", _REF_PREFIX])
        return [
            _SnapshotRef(*line.split("\x00")) for line in raw.decode("utf-8").split("\n") if line
        ]

    def _prune(self) -> None:
        """Delete refs beyond the newest ``MAX_SNAPSHOTS`` and let git gc drop their objects."""
        stale = self._refs()[:-MAX_SNAPSHOTS]
        if not stale:
            return
        payload = "".join(f"delete {_REF_PREFIX}{r.snapshot_id} {r.commit}\n" for r in stale)
        # Best effort: a concurrent pruner may already have deleted some of these refs.
        with contextlib.suppress(SnapshotError):
            self._git(["update-ref", "--stdin"], input_bytes=payload.encode("utf-8"))
            self._git(["gc", "--auto", "--quiet"])

    def create(self, *, label: str = "") -> SnapshotRecord:
        """Capture current eligible workspace files as a new snapshot."""
        tree = self._write_tree()
        now = datetime.now(UTC)
        snap_id = f"{now.strftime('%Y%m%d-%H%M%S-%f')}-{uuid.uuid4().hex[:6]}"
        label = " ".join(label.split())
        commit = self._commit(tree, label, f"{int(now.timestamp())} +0000")
        # Empty old value: fail rather than overwrite an existing ref.
        self._git(["update-ref", _REF_PREFIX + snap_id, commit, ""])
        self._prune()
        return SnapshotRecord(
            snapshot_id=snap_id,
            tree=tree,
            created_at=now.replace(microsecond=0).isoformat(),
            label=label,
            cwd=str(self.cwd),
        )

    def finalize(self, snapshot_id: str) -> None:
        """Record the post-run workspace tree so later rollbacks detect user edits."""
        ref = next((r for r in self._refs() if r.snapshot_id == snapshot_id), None)
        if ref is None:
            raise SnapshotError(f"Unknown snapshot: {snapshot_id}")
        pre = ref.parent or ref.commit
        post = self._commit(self._write_tree(), ref.label, ref.author_date, parent=pre)
        # Old value: fail if another writer moved the ref since we read it.
        self._git(["update-ref", _REF_PREFIX + snapshot_id, post, ref.commit])

    def list(self) -> builtins.list[SnapshotRecord]:
        """List snapshots recorded for this workspace (oldest first)."""
        refs = self._refs()
        finalized = [r for r in refs if r.parent]
        pre_trees: dict[str, str] = {}
        if finalized:
            query = "".join(f"{r.parent}^{{tree}}\n" for r in finalized)
            out = self._git(
                ["cat-file", "--batch-check=%(objectname)"], input_bytes=query.encode("ascii")
            )
            pre_trees = dict(
                zip((r.parent for r in finalized), out.decode("ascii").split(), strict=True)
            )
        return [
            SnapshotRecord(
                snapshot_id=r.snapshot_id,
                tree=pre_trees[r.parent] if r.parent else r.tree,
                post_tree=r.tree if r.parent else None,
                created_at=datetime.fromtimestamp(int(r.author_date.split()[0]), UTC).isoformat(),
                label=r.label,
                cwd=str(self.cwd),
            )
            for r in refs
        ]

    def get(self, snapshot_id: str) -> SnapshotRecord | None:
        """Look up one snapshot by ID."""
        return next((r for r in self.list() if r.snapshot_id == snapshot_id), None)

    def diff(self, snapshot_id: str) -> str:
        """A unified diff of what changed since ``snapshot_id``: to its post-run tree, or
        to the workspace now while it is not finalized. Binary files are named only."""
        record = self.get(snapshot_id)
        if record is None:
            raise SnapshotError(f"Unknown snapshot: {snapshot_id}")
        after = record.post_tree or self._write_tree()
        out = self._git(
            [
                "diff-tree",
                "-r",
                "-p",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                record.tree,
                after,
            ]
        )
        return out.decode("utf-8", errors="replace")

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
