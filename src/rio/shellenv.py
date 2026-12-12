"""Environment filtering for ``/cmd/`` subprocesses and ``/env/``.

Small Python itself (``std=False``) cannot read ``os.environ``. Filtering the
environment passed to ``/cmd/`` and ``/env/`` keeps API keys, tokens, and secrets out of
command output by default, while letting users customize rules in
``~/.config/rio/config.json`` (never from a repository).
"""

from __future__ import annotations

import fnmatch
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from rio._util import load_user_config

CORE_ENV = frozenset(
    {
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "LOGNAME",
        "PATH",
        "SHELL",
        "TERM",
        "TMPDIR",
        "USER",
        "TZ",
    }
)
DEFAULT_ENV_EXCLUDES = (
    "*KEY*",
    "*SECRET*",
    "*TOKEN*",
    "*PASS*",
    "*PWD*",
    "*CREDENTIAL*",
    "*AUTH*",
    "*COOKIE*",
    "*PRIVATE*",
    "SSH_AUTH_SOCK",
    "GPG_AGENT_INFO",
    "KUBECONFIG",
    "DATABASE_URL",
    "REDIS_URL",
)
_ALWAYS_STRIP_ENV = frozenset({"RIO_MCP_SOCKET_TOKEN", "RIO_INBOX_KEY"})
# Names the default secret patterns match by accident (*AUTH*, *PWD*) but which hold no secret.
NOT_SECRET_ENV = frozenset(
    {
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_AUTHOR_DATE",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
        "GIT_COMMITTER_DATE",
        "PWD",
        "OLDPWD",
    }
)


@dataclass
class EnvPolicy:
    """Subprocess and ``/env/`` environment policy."""

    inherit: Literal["all", "core", "none"] = "all"
    drop_secrets: bool = True
    exclude: list[str] = field(default_factory=list)
    include_only: list[str] = field(default_factory=list)
    set: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.inherit not in ("all", "core", "none"):
            raise ValueError(f"Invalid env_policy.inherit: {self.inherit!r}")
        if not isinstance(self.drop_secrets, bool):
            raise ValueError("env_policy.drop_secrets must be a boolean")
        if not isinstance(self.exclude, list) or not all(isinstance(x, str) for x in self.exclude):
            raise ValueError("env_policy.exclude must be a list of strings")
        if not isinstance(self.include_only, list) or not all(
            isinstance(x, str) for x in self.include_only
        ):
            raise ValueError("env_policy.include_only must be a list of strings")
        if not isinstance(self.set, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in self.set.items()
        ):
            raise ValueError("env_policy.set must be a dict of string pairs")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EnvPolicy:
        exclude = data.get("exclude", [])
        include_only = data.get("include_only", [])
        env_set = data.get("set", {})
        return cls(
            inherit=data.get("inherit", "all"),
            drop_secrets=data.get("drop_secrets", True),
            exclude=list(exclude) if isinstance(exclude, list) else exclude,
            include_only=list(include_only) if isinstance(include_only, list) else include_only,
            set=dict(env_set) if isinstance(env_set, dict) else env_set,
        )


def load_env_policy(home: Path | None = None) -> EnvPolicy:
    """Read optional ``env_policy`` from ``~/.config/rio/config.json``; never from a repo."""
    section = load_user_config(home).get("env_policy")
    return EnvPolicy.from_dict(section) if isinstance(section, dict) else EnvPolicy()


def _matches(name: str, patterns: Sequence[str]) -> bool:
    upper = name.upper()
    return any(fnmatch.fnmatchcase(upper, pattern.upper()) for pattern in patterns)


def filter_env(
    env: Mapping[str, str],
    policy: EnvPolicy | None = None,
) -> dict[str, str]:
    """Return a filtered environment dictionary according to ``policy``."""
    active = policy if policy is not None else EnvPolicy()
    if active.inherit == "none":
        out: dict[str, str] = {}
    elif active.inherit == "core":
        out = {k: v for k, v in env.items() if k in CORE_ENV}
    else:
        out = dict(env)

    if active.drop_secrets:
        out = {
            k: v
            for k, v in out.items()
            if k in NOT_SECRET_ENV or not _matches(k, DEFAULT_ENV_EXCLUDES)
        }
    if active.exclude:
        out = {k: v for k, v in out.items() if not _matches(k, active.exclude)}

    if active.include_only:
        upper_only = [pattern.upper() for pattern in active.include_only]
        out = {
            k: v
            for k, v in out.items()
            if any(fnmatch.fnmatchcase(k.upper(), pat) for pat in upper_only)
        }

    for key in _ALWAYS_STRIP_ENV:
        out.pop(key, None)

    for key, val in active.set.items():
        out[key] = val
    return out
