"""rio-sandbox: run Rio's ``/cmd`` commands in an OS sandbox.

A Rio extension that registers an ``ExecutionBackend``: each command runs under
Seatbelt (``sandbox-exec``) on macOS or bubblewrap (``bwrap``) on Linux, with the
policy in ``~/.config/rio/sandbox.json`` (see ``rio_sandbox.policy``). With
``"net": "deny"`` it also closes Rio's ``/net`` device. If the sandbox tool is
missing, commands fail instead of running unsandboxed.

Enable it with ``"extensions": ["rio_sandbox"]`` in ``~/.config/rio/config.json``
or ``rio run -e rio_sandbox``.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from contextlib import suppress
from typing import IO, Any

from rio.extensions import (
    CmdBackend,
    CmdStartRequest,
    ExecutionBackend,
    ExtensionAPI,
    ExtensionContext,
    NetBackend,
)
from rio_sandbox.policy import Policy, bwrap_argv, seatbelt_argv, seatbelt_profile

EXTENSION_API_VERSION = 1
__version__ = "0.1.0"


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


def command_argv(
    policy: Policy, req: CmdStartRequest, ctx: ExtensionContext, platform: str = sys.platform
) -> list[str]:
    """The sandboxed argv for one ``/cmd`` request; raises if no sandbox is available."""
    workspace = ctx.cwd.resolve()
    tmp = (ctx.run_dir / "sandbox-tmp").resolve()
    tmp.mkdir(parents=True, exist_ok=True)
    if platform == "darwin":
        if shutil.which("sandbox-exec") is None:
            raise OSError("rio-sandbox: sandbox-exec not found; refusing to run unsandboxed")
        profile = ctx.run_dir / "sandbox.sb"
        profile.write_text(seatbelt_profile(policy, workspace, tmp), encoding="utf-8")
        return seatbelt_argv(profile, req.command)
    if platform.startswith("linux"):
        if shutil.which("bwrap") is None:
            raise OSError("rio-sandbox: bwrap not found; refusing to run unsandboxed")
        return bwrap_argv(policy, workspace, tmp, req.cwd, req.command)
    raise OSError(f"rio-sandbox: no sandbox for platform {platform!r}")


def setup(rio: ExtensionAPI) -> None:
    policy = Policy.load()

    def start(req: CmdStartRequest, ctx: ExtensionContext) -> _Handle:
        argv = command_argv(policy, req, ctx)
        tmp = str((ctx.run_dir / "sandbox-tmp").resolve())
        env = {**req.env, "TMPDIR": tmp}
        out = req.out_path.open("wb")
        err = req.err_path.open("wb")
        try:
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
    if policy.net == "deny":

        def denied(*_args: Any) -> str:
            raise PermissionError('/net is closed by rio-sandbox ("net": "deny")')

        net = NetBackend(read=denied, write=denied)

    rio.register_backend(
        ExecutionBackend(
            name="sandbox",
            description="OS sandbox for /cmd (Seatbelt or bubblewrap)",
            cmd=CmdBackend(start=start),
            net=net,
        )
    )
