"""Sandbox policy and how it maps to Seatbelt (macOS) and bubblewrap (Linux).

The policy is read from ``$XDG_CONFIG_HOME/rio/sandbox.json`` (default
``~/.config/rio/sandbox.json``)::

    {"write": ["~/.cache"], "deny_read": ["~/secrets"], "net": "deny"}

A command may write only to the workspace, its own ``TMPDIR``, and the ``write``
paths; shared temp directories (``/tmp``, macOS ``/var/folders``) are not
writable. It may read everything except the ``deny_read`` paths. ``net`` is
``"allow"`` (default) or ``"deny"``. Lists extend the defaults below.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

NetMode = Literal["allow", "deny"]

DEFAULT_WRITE = ("~/.cache", "~/Library/Caches")
DEFAULT_DENY_READ = (
    "~/.ssh",
    "~/.aws",
    "~/.azure",
    "~/.gnupg",
    "~/.kube",
    "~/.docker/config.json",
    "~/.netrc",
    "~/.npmrc",
    "~/.pypirc",
    "~/.config/gh",
    "~/.config/gcloud",
    "~/Library/Keychains",
)


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME", "")
    root = Path(base) if os.path.isabs(base) else Path.home() / ".config"
    return root / "rio" / "sandbox.json"


def _paths(raw: object, name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
        raise ValueError(f"sandbox.json: {name} must be a list of paths")
    return [p.strip() for p in raw]


def _real(path: str) -> Path:
    """Absolute, symlink-free path; Seatbelt matches real paths (``/private/var``)."""
    return Path(path).expanduser().resolve()


@dataclass
class Policy:
    """What a sandboxed command may write, read, and reach."""

    write: list[Path] = field(default_factory=list)
    deny_read: list[Path] = field(default_factory=list)
    net: NetMode = "allow"

    @classmethod
    def load(cls, path: Path | None = None) -> Policy:
        """Read ``sandbox.json``; a missing file means the defaults."""
        target = path if path is not None else config_path()
        raw: object = {}
        if target.is_file():
            raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("sandbox.json must be a JSON object")
        unknown = set(raw) - {"write", "deny_read", "net"}
        if unknown:
            raise ValueError(f"sandbox.json: unknown keys {sorted(unknown)}")
        net = raw.get("net", "allow")
        if net not in ("allow", "deny"):
            raise ValueError('sandbox.json: net must be "allow" or "deny"')
        return cls(
            write=[_real(p) for p in (*DEFAULT_WRITE, *_paths(raw.get("write"), "write"))],
            deny_read=[
                _real(p) for p in (*DEFAULT_DENY_READ, *_paths(raw.get("deny_read"), "deny_read"))
            ],
            net=net,
        )


def _sb_str(path: Path) -> str:
    return json.dumps(str(path))


def seatbelt_profile(policy: Policy, workspace: Path, tmp: Path) -> str:
    """A Seatbelt profile: later rules override earlier ones."""
    writable = [workspace, tmp, *policy.write]
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        "(allow file-write*",
        *(f"  (subpath {_sb_str(p)})" for p in writable),
        '  (literal "/dev/null") (literal "/dev/tty") (regex #"^/dev/fd/"))',
    ]
    if policy.deny_read:
        lines.append("(deny file-read* file-write*")
        lines.extend(f"  (subpath {_sb_str(p)})" for p in policy.deny_read)
        lines[-1] += ")"
    if policy.net == "deny":
        lines.append("(deny network*)")
    return "\n".join(lines) + "\n"


def seatbelt_argv(profile_file: Path, command: str) -> list[str]:
    return ["sandbox-exec", "-f", str(profile_file), "bash", "-c", command]


def bwrap_argv(policy: Policy, workspace: Path, tmp: Path, cwd: Path, command: str) -> list[str]:
    """bubblewrap: read-only root, writable binds, hidden secrets, optional no network."""
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    argv += ["--tmpfs", "/tmp"]
    for path in (workspace, tmp, *policy.write):
        if path.exists():
            argv += ["--bind", str(path), str(path)]
    for path in policy.deny_read:
        if path.is_dir():
            argv += ["--tmpfs", str(path)]
        elif path.exists():
            argv += ["--ro-bind", "/dev/null", str(path)]
    if policy.net == "deny":
        argv.append("--unshare-net")
    argv += ["--die-with-parent", "--chdir", str(cwd), "--", "bash", "-c", command]
    return argv
