"""Shared low-level utilities: user config loading, process cleanup, private I/O, launch files."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _xdg_dir(env: str, default: str) -> Path:
    """``$env/rio`` (XDG Base Directory), or legacy ``~/.rio`` while only that exists."""
    base = os.environ.get(env, "")
    path = (Path(base) if os.path.isabs(base) else Path.home() / default) / "rio"
    legacy = Path.home() / ".rio"
    return legacy if legacy.is_dir() and not path.exists() else path


def config_dir() -> Path:
    """User config: ``$XDG_CONFIG_HOME/rio``, default ``~/.config/rio``."""
    return _xdg_dir("XDG_CONFIG_HOME", ".config")


def state_dir() -> Path:
    """Runs and snapshots: ``$XDG_STATE_HOME/rio``, default ``~/.local/state/rio``."""
    return _xdg_dir("XDG_STATE_HOME", ".local/state")


def load_user_config(home: Path | None = None) -> dict[str, Any]:
    """Read user-owned ``config.json`` from the config dir; never reads from a repo."""
    rio_home = home or config_dir()
    path = rio_home / "config.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and restrict ``path`` permissions to ``0700``."""
    path.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(path, 0o700)
    return path


def write_private_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """Write ``data`` to ``path`` without following symlinks and set ``mode`` via ``fchmod``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_NOFOLLOW, mode)
    try:
        with suppress(OSError):
            os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)


def kill_process_group(proc: subprocess.Popen[Any]) -> None:
    """Terminate ``proc`` and its entire POSIX process group."""
    with suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGKILL)


TERMINATE_GRACE_S = 5.0


def terminate_process_group(
    proc: subprocess.Popen[Any], grace_s: float = TERMINATE_GRACE_S
) -> None:
    """Send ``SIGTERM`` to ``proc``'s process group now and ``SIGKILL`` after ``grace_s``.

    Returns at once; a daemon thread escalates, so members (such as ``rio mcp``) can run
    their cleanup before stragglers are killed.
    """
    with suppress(ProcessLookupError, OSError):
        os.killpg(proc.pid, signal.SIGTERM)

    def _escalate() -> None:
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=grace_s)
        kill_process_group(proc)

    threading.Thread(target=_escalate, name="rio-terminate", daemon=True).start()


@dataclass
class CallScope:
    """Deadline and cancel signal of one codemode call, honoured by blocking OAFS reads."""

    deadline: float
    cancel: threading.Event = field(default_factory=threading.Event)

    def remaining(self) -> float:
        """Seconds left before the call's ``timeout_s`` (``time.monotonic`` based)."""
        return max(0.0, self.deadline - time.monotonic())

    def check(self, what: str) -> float:
        """Return the remaining seconds, or raise ``TimeoutError`` if cancelled or expired."""
        if self.cancel.is_set():
            raise TimeoutError(f"{what}: call cancelled")
        left = self.remaining()
        if left <= 0:
            raise TimeoutError(
                f"{what}: still pending when the call's timeout_s ran out; read it again later"
            )
        return left

    def wait(self, event: threading.Event, what: str) -> None:
        """Block until ``event`` is set; raise ``TimeoutError`` at the deadline or on cancel."""
        while not event.is_set():
            event.wait(min(self.check(what), 0.1))


def wait_event(event: threading.Event, scope: CallScope | None, what: str) -> None:
    """Wait for ``event``, bounded by ``scope`` when given."""
    if scope is None:
        event.wait()
    else:
        scope.wait(event, what)


def append_private_jsonl(path: Path, payload: dict[str, Any]) -> None:
    """Atomically append one JSON line to a ``0600`` file without following symlinks."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def assert_no_symlink_escape(path: Path, root: Path, *, allow_leaf_symlink: bool = False) -> None:
    """Raise ``OSError`` if any path component under ``root`` is a symlink or escapes ``root``."""
    resolved_root = root.resolve()
    try:
        rel = path.relative_to(root)
    except ValueError:
        try:
            rel = path.relative_to(resolved_root)
        except ValueError:
            raise OSError(f"Path escapes root {resolved_root}: {path}") from None
    cur = resolved_root
    parts = rel.parts
    for idx, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == "..":
            raise OSError(f"Path traversal not allowed: {path}")
        cur = cur / part
        is_leaf = idx == len(parts) - 1
        if cur.is_symlink() and not (is_leaf and allow_leaf_symlink):
            raise OSError(f"Refusing to follow symlink: {cur}")
    if not (allow_leaf_symlink and path.is_symlink()):
        try:
            path.resolve().relative_to(resolved_root)
        except ValueError:
            raise OSError(f"Resolved path escapes root {resolved_root}: {path}") from None


def _stage_lock_path(path: Path) -> Path:
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"rio-stage-{digest}.lock"


@contextmanager
def stage_launch_files(
    files: Mapping[Path, str], *, cwd: Path | None = None
) -> Generator[None, None, None]:
    """Write temporary launch files safely (no symlinks) and restore or remove them on exit.

    Each path is locked (``flock``) for the duration, so a second concurrent run that
    would stage the same file fails instead of saving the first run's file as "original".
    Restored files keep their original permission bits; only directories created here
    are removed.
    """
    resolved_cwd = cwd.resolve() if cwd is not None else None
    saved: dict[Path, tuple[bytes, int] | None] = {}
    created_dirs: list[Path] = []
    locks: list[int] = []
    try:
        for path in files:
            if path.is_symlink():
                raise OSError(f"Refusing to stage launch file over symlink: {path}")
            if resolved_cwd is not None:
                for candidate_root in (cwd, resolved_cwd):
                    if candidate_root is not None:
                        try:
                            path.relative_to(candidate_root)
                        except ValueError:
                            continue
                        assert_no_symlink_escape(path, candidate_root)
                        break
            lock_fd = os.open(_stage_lock_path(path), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(lock_fd)
                raise OSError(f"Another rio run is using launch file: {path}") from None
            locks.append(lock_fd)
            if path.exists():
                fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
                try:
                    handle = os.fdopen(fd, "rb")
                except BaseException:
                    os.close(fd)
                    raise
                with handle:
                    saved[path] = (handle.read(), stat.S_IMODE(os.fstat(handle.fileno()).st_mode))
            else:
                saved[path] = None
                if not path.parent.exists():
                    created_dirs.append(path.parent)
        try:
            for path, text in files.items():
                in_cwd = False
                if resolved_cwd is not None:
                    with suppress(ValueError):
                        path.resolve().relative_to(resolved_cwd)
                        in_cwd = True
                mode = 0o644 if in_cwd else 0o600
                write_private_bytes(path, text.encode("utf-8"), mode=mode)
            yield
        finally:
            for path, old in saved.items():
                if path.is_symlink():
                    continue
                if old is None:
                    path.unlink(missing_ok=True)
                else:
                    write_private_bytes(path, old[0], mode=old[1])
            for directory in created_dirs:
                with suppress(OSError):
                    directory.rmdir()
    finally:
        for lock_fd in locks:
            os.close(lock_fd)


@contextmanager
def guard_stdout() -> Generator[TextIO, None, None]:
    """Reserve the current ``sys.stdout`` for structured protocol output.

    Inside the context, ``sys.stdout`` points at ``sys.stderr`` so stray ``print()``
    calls from extensions or libraries cannot corrupt JSON/JSON-RPC frames.
    """
    protocol_out = sys.stdout
    sys.stdout = sys.stderr
    try:
        yield protocol_out
    finally:
        sys.stdout = protocol_out
