"""Example sandbox extension: route workspace I/O, /cmd/, /net/, and /env/ through a custom backend.

Demonstrates how OAFS stays transparent to the agent while an extension decides
where commands, files, network calls, and environment variables execute (for
example a container, micro-VM, remote SSH host, or isolated directory).

Run with:
    rio ext list -e examples/extensions/sandbox_backend.py
    rio run -e examples/extensions/sandbox_backend.py "Inspect the workspace and run ls"
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from rio._util import CallScope, kill_process_group
from rio.extensions import (
    CmdBackend,
    CmdHandle,
    CmdStartRequest,
    ExecutionBackend,
    ExtensionAPI,
    ExtensionContext,
    NetBackend,
    WorkspaceBackend,
)

EXTENSION_API_VERSION = 1


class _SandboxedHandle:
    def __init__(self, proc: subprocess.Popen[bytes], out_fh: object, err_fh: object) -> None:
        self._proc = proc
        self._out_fh = out_fh
        self._err_fh = err_fh

    @property
    def pid(self) -> int:
        return self._proc.pid

    def wait(self, timeout_s: float | None = None) -> int:
        try:
            return self._proc.wait(timeout=timeout_s)
        finally:
            if self._proc.poll() is not None:
                getattr(self._out_fh, "close", lambda: None)()
                getattr(self._err_fh, "close", lambda: None)()

    def kill(self) -> None:
        kill_process_group(self._proc)


def setup(rio: ExtensionAPI) -> None:
    """Register a read-only-protected workspace and isolated command/network backend."""

    def _safe_target(rel_path: str, ctx: ExtensionContext) -> Path:
        target = (ctx.cwd / rel_path).resolve() if rel_path else ctx.cwd.resolve()
        if not target.is_relative_to(ctx.cwd.resolve()):
            raise PermissionError(f"Sandbox blocked path outside workspace: {rel_path!r}")
        if ".git" in target.relative_to(ctx.cwd.resolve()).parts:
            raise PermissionError("Sandbox blocked access to .git/")
        return target

    def ws_read(rel_path: str, ctx: ExtensionContext) -> bytes:
        target = _safe_target(rel_path, ctx)
        if target.is_dir():
            raise IsADirectoryError(rel_path)
        return target.read_bytes()

    def ws_write(rel_path: str, data: bytes, append: bool, ctx: ExtensionContext) -> None:
        target = _safe_target(rel_path, ctx)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("ab" if append else "wb") as handle:
            handle.write(data)

    def ws_list(rel_path: str, ctx: ExtensionContext) -> list[str]:
        target = _safe_target(rel_path, ctx)
        if not target.is_dir():
            raise FileNotFoundError(rel_path)
        return sorted(
            c.name + "/" if c.is_dir() else c.name for c in target.iterdir() if c.name != ".git"
        )

    def ws_is_dir(rel_path: str, ctx: ExtensionContext) -> bool:
        try:
            return _safe_target(rel_path, ctx).is_dir()
        except PermissionError:
            return False

    def cmd_start(req: CmdStartRequest, ctx: ExtensionContext) -> CmdHandle:
        # Swap this Popen for `docker exec`, `ssh`, `bwrap`, or a micro-VM daemon.
        out_fh = req.out_path.open("wb")
        err_fh = req.err_path.open("wb")
        proc = subprocess.Popen(
            ["bash", "-c", req.command],
            cwd=req.cwd,
            env={**req.env, "RIO_SANDBOX": "example"},
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            start_new_session=True,
        )
        return _SandboxedHandle(proc, out_fh, err_fh)

    def net_blocked(_rest: list[str], _scope: CallScope | None, _ctx: ExtensionContext) -> str:
        raise PermissionError("Network access is disabled by sandbox_backend")

    def net_write_blocked(
        _rest: list[str], _payload: str, _scope: CallScope | None, _ctx: ExtensionContext
    ) -> str:
        raise PermissionError("Network access is disabled by sandbox_backend")

    rio.register_backend(
        ExecutionBackend(
            name="example-sandbox",
            description="Blocks .git/ workspace access, tags /cmd/ env, and disables /net/",
            cmd=CmdBackend(start=cmd_start, is_dir=ws_is_dir),
            workspace=WorkspaceBackend(
                read=ws_read, write=ws_write, list_dir=ws_list, is_dir=ws_is_dir
            ),
            net=NetBackend(read=net_blocked, write=net_write_blocked),
            env=lambda _ctx: {"RIO_SANDBOX": "example"},
        )
    )
