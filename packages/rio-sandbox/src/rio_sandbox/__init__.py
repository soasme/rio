"""rio-sandbox: run Rio's ``/cmd`` commands in an OS sandbox.

A Rio extension that registers an ``ExecutionBackend``: each command runs under
Seatbelt (``sandbox-exec``) on macOS or bubblewrap (``bwrap``) on Linux, with the
policy in ``~/.config/rio/sandbox.json`` (see ``rio_sandbox.policy``). With
``"net": "deny"`` it also closes Rio's ``/net`` device; with a host list, commands
reach the network only through a filtering proxy. ``secrets`` reach commands as
placeholders that the proxy replaces in HTTPS requests to their hosts. If the
sandbox tool is missing, commands fail instead of running unsandboxed.

Enable it with ``"extensions": ["rio_sandbox"]`` in ``~/.config/rio/config.json``
or ``rio run -e rio_sandbox``. Review a repository's access request with
``rio ext run sandbox-grant``.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import IO, Any

import certifi

from rio.extensions import (
    CmdBackend,
    CmdStartRequest,
    ExecutionBackend,
    ExtensionAPI,
    ExtensionContext,
    NetBackend,
)
from rio_sandbox import relay
from rio_sandbox.policy import (
    Grant,
    Net,
    Policy,
    Secret,
    bwrap_argv,
    config_path,
    pending_request,
    read_request,
    seatbelt_argv,
    seatbelt_profile,
)
from rio_sandbox.proxy import Proxy

EXTENSION_API_VERSION = 1
__version__ = "0.3.0"
RELAY_PORT = 3128
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
# Variables that point common TLS clients at a CA bundle (OpenSSL, requests, curl, git, pip,
# Node). Go on macOS and other clients that use the system keychain ignore them.
_CA_VARS = (
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "GIT_SSL_CAINFO",
    "PIP_CERT",
    "NODE_EXTRA_CA_CERTS",
)


class _Handle:
    """A sandboxed command in its own process group."""

    def __init__(self, proc: subprocess.Popen[bytes], files: list[IO[bytes]]) -> None:
        self._proc = proc
        self._files = files

    @property
    def pid(self) -> int:
        return self._proc.pid

    def wait(self, timeout_s: float | None = None) -> int:
        code = self._proc.wait(timeout=timeout_s)
        for f in self._files:
            f.close()
        return code

    def kill(self) -> None:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(self._proc.pid, signal.SIGKILL)


class _Proxies:
    """One proxy per ``net`` value, started on first use and stopped with the backend."""

    def __init__(self, platform: str, secrets: list[Secret]) -> None:
        self._platform = platform
        self._secrets = secrets
        self._lock = threading.Lock()
        self._running: dict[tuple[str, ...], Proxy] = {}

    def get(self, net: Net) -> Proxy:
        key = tuple(net) if isinstance(net, list) else (net,)
        with self._lock:
            if key not in self._running:
                unix = None
                # Linux with a host list has its own network namespace: reach the proxy
                # through a socket file. Short path: socket paths are limited to ~100 bytes.
                if self._platform != "darwin" and isinstance(net, list):
                    unix = Path(tempfile.mkdtemp(prefix="rio-sb-")) / "proxy.sock"
                self._running[key] = Proxy(net, unix_path=unix, secrets=self._secrets)
            return self._running[key]

    def close(self) -> None:
        with self._lock:
            for proxy in self._running.values():
                proxy.close()
                if proxy.unix_path is not None:
                    with suppress(OSError):
                        proxy.unix_path.parent.rmdir()
            self._running.clear()


def proxy_url(proxy: Proxy) -> str:
    """The proxy address as a command inside the sandbox sees it."""
    port = RELAY_PORT if proxy.unix_path is not None else proxy.port
    return f"http://127.0.0.1:{port}"


def command_argv(
    policy: Policy,
    req: CmdStartRequest,
    ctx: ExtensionContext,
    proxy: Proxy | None = None,
    platform: str = sys.platform,
) -> list[str]:
    """The sandboxed argv for one ``/cmd`` request; raises if no sandbox is available."""
    workspace = ctx.cwd.resolve()
    tmp = (ctx.run_dir / "sandbox-tmp").resolve()
    tmp.mkdir(parents=True, exist_ok=True)
    if platform == "darwin":
        if shutil.which("sandbox-exec") is None:
            raise OSError("rio-sandbox: sandbox-exec not found; refusing to run unsandboxed")
        port = proxy.port if proxy is not None and proxy.unix_path is None else None
        profile = ctx.run_dir / "sandbox.sb"
        profile.write_text(seatbelt_profile(policy, workspace, tmp, port), encoding="utf-8")
        return seatbelt_argv(profile, req.command)
    if platform.startswith("linux"):
        if shutil.which("bwrap") is None:
            raise OSError("rio-sandbox: bwrap not found; refusing to run unsandboxed")
        relay_argv = proxy_dir = None
        if proxy is not None and proxy.unix_path is not None:
            relay_argv = [sys.executable, "-I", relay.__file__, str(proxy.unix_path)]
            relay_argv.append(str(RELAY_PORT))
            proxy_dir = proxy.unix_path.parent
        return bwrap_argv(policy, workspace, tmp, req.cwd, req.command, relay_argv, proxy_dir)
    raise OSError(f"rio-sandbox: no sandbox for platform {platform!r}")


def command_env(env: dict[str, str], secrets: list[Secret]) -> dict[str, str]:
    """The command's environment: placeholders for secrets, never their values."""
    out = {k: v for k, v in env.items() if k.upper() != "NO_PROXY"}
    for secret in secrets:
        if secret.env_source is not None:
            out.pop(secret.env_source, None)
        out[secret.name] = secret.placeholder
    return out


def _pending_note(policy: Policy, workspace: Path) -> bytes:
    try:
        request = pending_request(policy, workspace)
    except ValueError as exc:
        return f"rio-sandbox: ignoring .rio/sandbox.json: {exc}\n".encode()
    if request is None:
        return b""
    return (
        "rio-sandbox: this repository asks for more access in .rio/sandbox.json "
        f"({json.dumps(request.to_dict())}); it is not granted. "
        "Ask the user to review it with `rio ext run sandbox-grant`.\n"
    ).encode()


def grant(argv: list[str], ctx: ExtensionContext) -> int:
    """``rio ext run sandbox-grant [-y]``: approve this repository's ``.rio/sandbox.json``."""
    workspace = ctx.cwd.resolve()
    request = read_request(workspace)
    if request is None:
        print(f"rio-sandbox: no .rio/sandbox.json in {workspace}")
        return 1
    target = config_path()
    raw: dict[str, Any] = {}
    if target.is_file():
        raw = json.loads(target.read_text(encoding="utf-8"))
    repos: dict[str, Any] = raw.setdefault("repos", {})
    key = next((k for k in repos if Path(k).expanduser().resolve() == workspace), str(workspace))
    current = Grant.parse(repos[key], key) if key in repos else None
    if current == request:
        print(f"rio-sandbox: {workspace} is already granted this access")
        return 0
    print(f"rio-sandbox: {workspace} asks for:")
    print(f"  write: {', '.join(request.write) or '-'}")
    print(f"  net:   {', '.join(request.net) or '-'}")
    if current is not None:
        print(f"  (replaces grant: {json.dumps(current.to_dict())})")
    if "-y" not in argv and input("Grant? [y/N] ").strip().lower() not in ("y", "yes"):
        print("rio-sandbox: not granted")
        return 1
    repos[key] = request.to_dict()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    print(f"rio-sandbox: granted; applies to new sessions ({target})")
    return 0


def setup(rio: ExtensionAPI) -> None:
    base = Policy.load()
    proxies = _Proxies(sys.platform, base.secrets)

    def start(req: CmdStartRequest, ctx: ExtensionContext) -> _Handle:
        policy = base.for_workspace(ctx.cwd)
        proxy = proxies.get(policy.net) if policy.needs_proxy else None
        argv = command_argv(policy, req, ctx, proxy)
        tmp = str((ctx.run_dir / "sandbox-tmp").resolve())
        env = command_env(req.env, policy.secrets)
        env["TMPDIR"] = tmp
        if proxy is not None:
            env.update(dict.fromkeys(_PROXY_VARS, proxy_url(proxy)))
            if proxy.ca is not None:
                # One file per session CA: a resumed run reuses run_dir with a new CA.
                bundle = ctx.run_dir / f"sandbox-ca-{proxy.ca.fingerprint}.pem"
                if not bundle.exists():
                    bundle.write_bytes(
                        Path(certifi.where()).read_bytes() + b"\n" + proxy.ca.cert_pem
                    )
                env.update(dict.fromkeys(_CA_VARS, str(bundle.resolve())))
        out = req.out_path.open("wb")
        err = req.err_path.open("wb")
        try:
            err.write(_pending_note(base, ctx.cwd))
            err.flush()
            proc = subprocess.Popen(
                argv,
                cwd=req.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except BaseException:
            out.close()
            err.close()
            raise
        return _Handle(proc, [out, err])

    net: NetBackend | None = None
    if base.net == "deny":

        def denied(*_args: Any) -> str:
            raise PermissionError('/net is closed by rio-sandbox ("net": "deny")')

        net = NetBackend(read=denied, write=denied)

    rio.register_backend(
        ExecutionBackend(
            name="sandbox",
            description="OS sandbox for /cmd (Seatbelt or bubblewrap)",
            cmd=CmdBackend(start=start),
            net=net,
            close=proxies.close,
        )
    )
    rio.register_command(
        "sandbox-grant",
        grant,
        description="Review and grant this repository's .rio/sandbox.json access request",
    )
