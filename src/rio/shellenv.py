"""Environment filtering for ``/rio/cmd/`` subprocesses.

Small Python itself (``std=False``) cannot read ``os.environ``. Filtering the
environment passed to ``/rio/cmd/`` keeps API keys, tokens, and secrets out of
command output by default, while letting users customize rules in
``~/.rio/config.json`` (never from a repository).
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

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
DEFAULT_ENV_EXCLUDES = ("*KEY*", "*SECRET*", "*TOKEN*")


class EnvPolicy(BaseModel):
    """Subprocess environment policy for ``/rio/cmd/`` jobs."""

    model_config = ConfigDict(extra="ignore")

    inherit: Literal["all", "core", "none"] = "all"
    drop_secrets: bool = True
    exclude: list[str] = Field(default_factory=list)
    include_only: list[str] = Field(default_factory=list)
    set: dict[str, str] = Field(default_factory=dict)


def load_env_policy(home: Path | None = None) -> EnvPolicy:
    """Read optional ``env_policy`` from ``~/.rio/config.json``; never from a repo."""
    rio_home = home or (Path.home() / ".rio")
    path = rio_home / "config.json"
    if not path.is_file():
        return EnvPolicy()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return EnvPolicy()
    if not isinstance(raw, dict):
        return EnvPolicy()
    section = raw.get("env_policy")
    if not isinstance(section, dict):
        return EnvPolicy()
    return EnvPolicy.model_validate(section)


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

    excludes = list(DEFAULT_ENV_EXCLUDES) if active.drop_secrets else []
    excludes.extend(active.exclude)
    if excludes:
        upper_excludes = [pattern.upper() for pattern in excludes]
        out = {
            k: v
            for k, v in out.items()
            if not any(fnmatch.fnmatchcase(k.upper(), pat) for pat in upper_excludes)
        }

    if active.include_only:
        upper_only = [pattern.upper() for pattern in active.include_only]
        out = {
            k: v
            for k, v in out.items()
            if any(fnmatch.fnmatchcase(k.upper(), pat) for pat in upper_only)
        }

    for key, val in active.set.items():
        out[key] = val
    return out
