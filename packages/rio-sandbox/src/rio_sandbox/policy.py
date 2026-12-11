"""Sandbox policy and how it maps to Seatbelt (macOS) and bubblewrap (Linux).

The policy is read from ``$XDG_CONFIG_HOME/rio/sandbox.json`` (default
``~/.config/rio/sandbox.json``)::

    {"write": ["~/.cargo"], "deny_read": ["~/secrets"], "net": ["github.com", "*.pypi.org"],
     "repos": {"~/src/app": {"net": ["registry.npmjs.org"], "write": ["~/.npm"]}}}

A command may write only to the workspace, its own ``TMPDIR``, and the ``write``
paths; shared temp directories (``/tmp``, macOS ``/var/folders``) are not
writable. It may read everything except the ``deny_read`` paths and Rio's own
config directory. ``net`` is ``"allow"`` (default), ``"deny"``, or a list of host
patterns reached through a filtering proxy. Lists extend the defaults below.

``secrets`` maps an environment variable to where its value comes from and the
hosts it may be sent to. The command sees only a placeholder; the proxy puts the
real value into HTTPS requests to those hosts::

    "secrets": {"GH_TOKEN": {"from": "cmd:gh auth token", "hosts": ["api.github.com"]}}

``repos`` holds grants the user approved for one workspace (``rio ext run
sandbox-grant``): extra ``write`` paths and ``net`` hosts. A repository asks for
them in ``.rio/sandbox.json`` but can never grant them to itself.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

NetMode = Literal["allow", "deny"]
Net = NetMode | list[str]
REQUEST_FILE = Path(".rio") / "sandbox.json"
SECRET_TIMEOUT_S = 30
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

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


def _strings(raw: object, name: str, where: str = "sandbox.json") -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(p, str) and p.strip() for p in raw):
        raise ValueError(f"{where}: {name} must be a list of non-empty strings")
    return [p.strip() for p in raw]


def _object(raw: object, keys: set[str], where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a JSON object")
    unknown = set(raw) - keys
    if unknown:
        raise ValueError(f"{where}: unknown keys {sorted(unknown)}")
    return raw


def _net(raw: object) -> Net:
    if raw == "allow":
        return "allow"
    if raw == "deny":
        return "deny"
    if isinstance(raw, list):
        return [h.lower() for h in _strings(raw, "net")]
    raise ValueError('sandbox.json: net must be "allow", "deny", or a list of hosts')


@dataclass
class Grant:
    """Extra access for one workspace: paths to write and hosts to reach."""

    write: list[str] = field(default_factory=list)
    net: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, raw: object, where: str) -> Grant:
        data = _object(raw, {"write", "net"}, where)
        return cls(
            write=_strings(data.get("write"), "write", where),
            net=[h.lower() for h in _strings(data.get("net"), "net", where)],
        )

    def to_dict(self) -> dict[str, list[str]]:
        return {"write": self.write, "net": self.net}


@dataclass
class Secret:
    """A value the command names by placeholder and the proxy sends to ``hosts``."""

    name: str
    source: str
    hosts: list[str]

    @classmethod
    def parse(cls, name: str, raw: object) -> Secret:
        where = f"sandbox.json: secrets[{name!r}]"
        if not _ENV_NAME.fullmatch(name):
            raise ValueError(f"{where}: name must be an environment variable name")
        data = _object(raw, {"from", "hosts"}, where)
        source = data.get("from")
        if not isinstance(source, str) or not source.startswith(("env:", "cmd:")):
            raise ValueError(f'{where}: from must be "env:VAR" or "cmd:COMMAND"')
        if source.startswith("env:") and not _ENV_NAME.fullmatch(source[4:]):
            raise ValueError(f"{where}: env: needs a variable name")
        hosts = [h.lower() for h in _strings(data.get("hosts"), "hosts", where)]
        if not hosts:
            raise ValueError(f"{where}: hosts must name at least one host")
        return cls(name=name, source=source, hosts=hosts)

    @property
    def placeholder(self) -> str:
        return f"rio-secret-{self.name}"

    @property
    def env_source(self) -> str | None:
        """The host variable the value is read from, if any."""
        return self.source[4:] if self.source.startswith("env:") else None

    def resolve(self) -> str:
        """Read the real value, on the host, outside the sandbox."""
        var = self.env_source
        if var is not None:
            value = os.environ.get(var, "")
        else:
            try:
                done = subprocess.run(
                    self.source[4:],
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=SECRET_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                raise OSError(f"rio-sandbox: secret {self.name}: command timed out") from None
            if done.returncode != 0:
                raise OSError(f"rio-sandbox: secret {self.name}: command exited {done.returncode}")
            value = done.stdout.strip()
        if not value:
            raise OSError(f"rio-sandbox: secret {self.name}: {self.source} is empty")
        return value

    def sent_to(self, host: str) -> bool:
        return host_allowed(self.hosts, host)


def read_request(workspace: Path) -> Grant | None:
    """The access a repository asks for in ``.rio/sandbox.json``, if any."""
    target = workspace / REQUEST_FILE
    if not target.is_file():
        return None
    return Grant.parse(json.loads(target.read_text(encoding="utf-8")), str(REQUEST_FILE))


def merge_net(base: Net, hosts: list[str]) -> Net:
    """Add granted hosts; a grant never takes access away."""
    if base == "allow" or not hosts:
        return base
    if base == "deny":
        return list(hosts)
    return [*base, *(h for h in hosts if h not in base)]


def host_allowed(net: Net, host: str) -> bool:
    if net == "allow":
        return True
    if net == "deny":
        return False
    name = host.strip().lower().rstrip(".")
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in net)


def _real(path: str) -> Path:
    """Absolute, symlink-free path; Seatbelt matches real paths (``/private/var``)."""
    return Path(path).expanduser().resolve()


@dataclass
class Policy:
    """What a sandboxed command may write, read, and reach."""

    write: list[Path] = field(default_factory=list)
    deny_read: list[Path] = field(default_factory=list)
    net: Net = "allow"
    repos: dict[Path, Grant] = field(default_factory=dict)
    secrets: list[Secret] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path | None = None) -> Policy:
        """Read ``sandbox.json``; a missing file means the defaults."""
        target = path if path is not None else config_path()
        raw: object = {}
        if target.is_file():
            raw = json.loads(target.read_text(encoding="utf-8"))
        data = _object(raw, {"write", "deny_read", "net", "repos", "secrets"}, "sandbox.json")
        repos = data.get("repos", {})
        if not isinstance(repos, dict):
            raise ValueError("sandbox.json: repos must be an object")
        secrets = data.get("secrets", {})
        if not isinstance(secrets, dict):
            raise ValueError("sandbox.json: secrets must be an object")
        deny_read = (*DEFAULT_DENY_READ, *_strings(data.get("deny_read"), "deny_read"))
        return cls(
            write=[_real(p) for p in (*DEFAULT_WRITE, *_strings(data.get("write"), "write"))],
            # Commands must never rewrite Rio's config or extensions.
            deny_read=[*(_real(p) for p in deny_read), target.parent.resolve()],
            net=_net(data.get("net", "allow")),
            repos={
                _real(key): Grant.parse(value, f"sandbox.json: repos[{key!r}]")
                for key, value in repos.items()
            },
            secrets=[Secret.parse(name, value) for name, value in secrets.items()],
        )

    @property
    def needs_proxy(self) -> bool:
        """Commands go through the proxy for a host list, or to receive secrets."""
        return isinstance(self.net, list) or (bool(self.secrets) and self.net == "allow")

    def grant_for(self, workspace: Path) -> Grant | None:
        """The grant for ``workspace``: the deepest granted directory containing it."""
        ws = workspace.resolve()
        keys = [key for key in self.repos if ws == key or ws.is_relative_to(key)]
        return self.repos[max(keys, key=lambda k: len(k.parts))] if keys else None

    def for_workspace(self, workspace: Path) -> Policy:
        """This policy plus the user's grant for ``workspace``; never less than the base."""
        grant = self.grant_for(workspace)
        if grant is None:
            return self
        return replace(
            self,
            write=[*self.write, *(_real(p) for p in grant.write)],
            net=merge_net(self.net, grant.net),
        )


def pending_request(policy: Policy, workspace: Path) -> Grant | None:
    """A ``.rio/sandbox.json`` request the user has not granted as written."""
    request = read_request(workspace)
    if request is None:
        return None
    grant = policy.repos.get(workspace.resolve())
    return None if grant == request else request


def _sb_str(path: Path) -> str:
    return json.dumps(str(path))


def seatbelt_profile(
    policy: Policy, workspace: Path, tmp: Path, proxy_port: int | None = None
) -> str:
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
    if policy.net != "allow":
        lines.append("(deny network*)")
        if isinstance(policy.net, list):
            if proxy_port is None:
                raise ValueError("a host list needs the proxy port")
            lines.append(f'(allow network-outbound (remote ip "localhost:{proxy_port}"))')
    return "\n".join(lines) + "\n"


def seatbelt_argv(profile_file: Path, command: str) -> list[str]:
    return ["sandbox-exec", "-f", str(profile_file), "bash", "-c", command]


def bwrap_argv(
    policy: Policy,
    workspace: Path,
    tmp: Path,
    cwd: Path,
    command: str,
    relay: list[str] | None = None,
    proxy_dir: Path | None = None,
) -> list[str]:
    """bubblewrap: read-only root, writable binds, hidden secrets, optional no network.

    With a host list the command has no network; ``relay`` (an argv prefix) runs
    inside the sandbox and forwards a loopback port to the proxy socket in
    ``proxy_dir``.
    """
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    argv += ["--tmpfs", "/tmp"]
    binds = [workspace, tmp, *policy.write]
    if isinstance(policy.net, list):
        if relay is None or proxy_dir is None:
            raise ValueError("a host list needs the relay and proxy directory")
        binds.append(proxy_dir)
    for path in binds:
        if path.exists():
            argv += ["--bind", str(path), str(path)]
    for path in policy.deny_read:
        if path.is_dir():
            argv += ["--tmpfs", str(path)]
        elif path.exists():
            argv += ["--ro-bind", "/dev/null", str(path)]
    if policy.net != "allow":
        argv.append("--unshare-net")
    argv += ["--die-with-parent", "--chdir", str(cwd), "--"]
    if isinstance(policy.net, list) and relay is not None:
        argv += relay
    argv += ["bash", "-c", command]
    return argv
