"""Rio's one tool: run core Python 3 code in Small Python with a model-chosen timeout."""

from __future__ import annotations

import posixpath
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import small_python

if TYPE_CHECKING:
    from temporal_typing import Ensures, Model, Requires
else:
    try:
        from temporal_typing import Ensures, Model, Requires
    except ImportError:

        class _ContractStub:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None:
                pass

        Ensures = Model = Requires = _ContractStub

from rio._util import CallScope, ensure_private_dir
from rio.stdlib_shims import install_stdlib_shims

if TYPE_CHECKING:
    from rio.cmd import CmdManager
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext
    from rio.inbox import EventInbox
    from rio.mcp_client import McpClient
    from rio.vfs import RioVfs

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 86_400
MAX_OUTPUT_BYTES = 40_000

IMPORT_HINT = (
    "Small Python provides core Python 3 and only small `json`, `os`, `os.path`, and `sys` "
    "modules. "
    "Use python to orchestrate files, /cmd, and /mnt services; for other stdlib or full Python 3, "
    'write a script to /mnt/scratch/<name>.py and run `python3 "$RIO_SCRATCH/<name>.py"` via /cmd.'
)
NAME_ERROR_HINT = (
    "Each python call starts a fresh interpreter; variables and functions from earlier calls "
    "do not persist. Redefine helpers inline, or store reusable scripts and state in /mnt/scratch/."
)

# Closure-wrapped `open()` bootstrap: leaves only `open` and `__rio_entries__` (removed by
# `install_stdlib_shims`) in the runtime.
_OPEN_BOOTSTRAP = """
def __rio_make_open(
    _builtin_open, _read, _exec, _list, _cwd, _has_ws, _ws_read, _ws_write, _ws_list
):
    class _RioFile:
        def __init__(self, path, mode="r"):
            self._path = path
            self._mode = mode
            self._data = None
            self._pos = 0
            self._writable = ("w" in mode) or ("a" in mode) or ("+" in mode)

        def write(self, data):
            # Plan 9: each write is one message; a following read returns its reply.
            if not self._writable:
                raise PermissionError("Virtual file is not open for writing: " + self._path)
            if not isinstance(data, str):
                raise TypeError("write() argument must be str")
            self._data = _exec(self._path, data)
            self._pos = 0
            return len(data)

        def flush(self):
            pass

        def seek(self, pos):
            self._pos = pos
            return pos

        def _load(self):
            if self._data is None:
                self._data = _read(self._path)
                self._pos = 0
            return self._data

        def read(self, size=-1):
            data = self._load()
            if size is None or size < 0:
                chunk = data[self._pos:]
                self._pos = len(data)
                return chunk
            chunk = data[self._pos : self._pos + size]
            self._pos += len(chunk)
            return chunk

        def readlines(self):
            return self.read().splitlines(True)

        def __iter__(self):
            return iter(self.readlines())

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

    class _WorkspaceFile:
        def __init__(self, path, mode="r"):
            self._path = path
            self._mode = mode
            self._binary = "b" in mode
            self._append = "a" in mode
            self._writable = ("w" in mode) or ("a" in mode) or ("+" in mode)
            self._readable = ("r" in mode) or ("+" in mode)
            self._pos = 0
            self._buf = b""
            if "w" in mode:
                _ws_write(path, b"", False)
            elif "a" in mode:
                if "+" in mode:
                    try:
                        self._buf = _ws_read(path)
                    except FileNotFoundError:
                        self._buf = b""
                    self._pos = len(self._buf)
            else:
                try:
                    self._buf = _ws_read(path)
                except (IsADirectoryError, FileNotFoundError) as err:
                    if mode not in ("r", "rt"):
                        raise
                    try:
                        entries = _ws_list(path)
                    except PermissionError:
                        raise
                    except Exception:
                        raise err
                    self._buf = "".join(name + "\\n" for name in entries).encode("utf-8")

        def read(self, size=-1):
            if not self._readable:
                raise PermissionError("File not open for reading: " + self._path)
            if self._binary:
                if size is None or size < 0:
                    chunk = self._buf[self._pos:]
                    self._pos = len(self._buf)
                    return chunk
                chunk = self._buf[self._pos : self._pos + size]
                self._pos += len(chunk)
                return chunk
            text = self._buf.decode("utf-8", errors="replace")
            if size is None or size < 0:
                chunk = text[self._pos:]
                self._pos = len(text)
                return chunk
            chunk = text[self._pos : self._pos + size]
            self._pos += len(chunk)
            return chunk

        def readline(self):
            rest = self.read()
            if not rest:
                return b"" if self._binary else ""
            nl = b"\\n" if self._binary else "\\n"
            idx = rest.find(nl)
            if idx < 0:
                return rest
            line = rest[: idx + 1]
            self._pos -= len(rest) - len(line)
            return line

        def readlines(self):
            return self.read().splitlines(True)

        def __iter__(self):
            return iter(self.readlines())

        def write(self, data):
            if not self._writable:
                raise PermissionError("File not open for writing: " + self._path)
            if self._binary:
                if not isinstance(data, (bytes, bytearray)):
                    raise TypeError("write() argument must be bytes")
                raw = bytes(data)
            else:
                if not isinstance(data, str):
                    raise TypeError("write() argument must be str")
                raw = data.encode("utf-8")
            if self._append:
                _ws_write(self._path, raw, True)
                self._buf = self._buf + raw
                if self._binary:
                    self._pos = len(self._buf)
                else:
                    self._pos = len(self._buf.decode("utf-8", errors="replace"))
            else:
                self._buf = self._buf[:self._pos] + raw + self._buf[self._pos + len(raw):]
                self._pos += len(raw) if self._binary else len(data)
                _ws_write(self._path, self._buf, False)
            return len(data)

        def writelines(self, lines):
            for line in lines:
                self.write(line)

        def seek(self, pos):
            self._pos = pos
            return pos

        def tell(self):
            return self._pos

        def flush(self):
            pass

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

    _VFS_PREFIXES = ("/dev", "/env", "/cmd", "/net", "/mnt")

    def _is_vfs(path):
        if not isinstance(path, str):
            return False
        # The workspace wins when cwd itself sits under an OAFS root (e.g. WSL /mnt/c/...).
        if _cwd != "/" and (path == _cwd or path.startswith(_cwd + "/")):
            return False
        if path == "/":
            return True
        for prefix in _VFS_PREFIXES:
            if path == prefix or path.startswith(prefix + "/"):
                return True
        return False

    def _is_tmp(path):
        if not isinstance(path, str):
            return False
        if _cwd != "/" and (path == _cwd or path.startswith(_cwd + "/")):
            return False
        return path == "/tmp" or path.startswith("/tmp/")

    def open(path, mode="r", *args, **kwargs):
        if _is_vfs(path):
            return _RioFile(path, mode)
        if _has_ws and not _is_tmp(path):
            return _WorkspaceFile(path, mode)
        try:
            return _builtin_open(path, mode, *args, **kwargs)
        except (IsADirectoryError, PermissionError, FileNotFoundError) as err:
            if mode not in ("r", "rt"):
                raise
            # Plan 9: reading a directory lists it.
            try:
                data = _list(path)
            except PermissionError:
                raise
            except Exception:
                raise err
            listing = _RioFile(path, "r")
            listing._data = data
            return listing

    def entries(path):
        # Directory names, `/` after subdirectories; same routing as open().
        if _is_vfs(path):
            return open(path).read().splitlines()
        if _has_ws and not _is_tmp(path):
            return list(_ws_list(path))
        return _list(path).splitlines()

    return open, entries

open, __rio_entries__ = __rio_make_open(
    open,
    __rio_read__,
    __rio_exec__,
    __rio_list__,
    __rio_cwd__,
    globals().pop("__rio_has_ws__", False),
    globals().pop("__rio_ws_read__", None),
    globals().pop("__rio_ws_write__", None),
    globals().pop("__rio_ws_list__", None),
)
del __rio_make_open, __rio_read__, __rio_exec__, __rio_list__, __rio_cwd__
"""


def resolve_workspace_rel(path: str, cwd: Path) -> str:
    """Resolve ``path`` lexically inside ``cwd`` without touching the host filesystem."""
    if not isinstance(path, str) or "\x00" in path:
        raise PermissionError(f"Permission denied: {path!r}")
    cwd_posix = cwd.resolve().as_posix().rstrip("/") or "/"
    if path.startswith("/"):
        norm = posixpath.normpath(path)
        if norm == cwd_posix:
            return ""
        prefix = "/" if cwd_posix == "/" else cwd_posix + "/"
        if norm.startswith(prefix):
            return norm[len(prefix) :]
        raise PermissionError(f"Permission denied: {path!r}")
    norm = posixpath.normpath(path)
    if norm == ".":
        return ""
    if norm == ".." or norm.startswith("../"):
        raise PermissionError(f"Permission denied: {path!r}")
    return norm


def _host_path(path: str, cwd: Path, scratch: Path) -> tuple[Path, Path]:
    """Return ``path`` on the host and the root it must stay under (workspace or ``/tmp``)."""
    raw = Path(path)
    # The workspace wins when cwd itself sits under /tmp.
    if raw.parts[:2] == ("/", "tmp") and not raw.resolve().is_relative_to(cwd):
        return scratch.joinpath(*raw.parts[2:]), scratch
    return cwd / raw, cwd


def is_link(path: str, cwd: Path, scratch: Path) -> bool:
    """Return whether ``path`` is a symlink inside the workspace or ``/tmp``; else False."""
    target, root = _host_path(path, cwd, scratch)
    return target.parent.resolve().is_relative_to(root.resolve()) and target.is_symlink()


def list_dir(path: str, cwd: Path, scratch: Path) -> str:
    """List a workspace or ``/tmp`` directory, one name per line, ``/`` after directories."""
    target, root = _host_path(path, cwd, scratch)
    target = target.resolve()
    if not target.is_relative_to(root.resolve()):
        raise PermissionError(f"Permission denied: {path!r}")
    if not target.is_dir():
        raise FileNotFoundError(f"No such directory: {path!r}")
    names = sorted(c.name + "/" if c.is_dir() else c.name for c in target.iterdir())
    return "".join(f"{name}\n" for name in names)


PYTHON = {
    "name": "python",
    "description": (
        "Orchestrate files, /cmd commands, and /mnt MCP services with Small Python "
        "(core Python 3, builtins, and small json, os, os.path, and sys modules). Each call "
        "starts a fresh interpreter: variables and functions do not persist across calls. "
        "For full Python 3 or other stdlib (re, csv, datetime, etc.), write a script to "
        "/mnt/scratch/<name>.py "
        'and run `python3 "$RIO_SCRATCH/<name>.py"` via /cmd. '
        "Everything is a file, as in Plan 9: open() reaches the workspace, a per-call /tmp, "
        "and /dev (cons(3)), /env (env(3)), /cmd (Inferno cmd(3)), /net (ip(3)), and /mnt "
        "(MCP tools, skills, inbox, persistent scratch/). Reading a directory lists it. "
        "A write is one message; reading the same open file returns the reply. "
        "Execution stops after timeout_s seconds (default 120); long output shows its "
        "head and tail and the full-output path."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "code": {"type": "string"},
            "timeout_s": {
                "type": "integer",
                "description": "seconds before execution is stopped",
            },
        },
        "required": ["code"],
        "additionalProperties": False,
    },
}


def call(
    args: dict[str, Any],
    cwd: Path,
    out: Path,
    *,
    vfs: RioVfs | None = None,
    mcp_client: McpClient | None = None,
    cmd_manager: CmdManager | None = None,
    inbox: EventInbox | None = None,
    extensions: ExtensionRuntime | None = None,
    ext_ctx: ExtensionContext | None = None,
    cancel: threading.Event | None = None,
) -> tuple[str, bool]:
    """Validate and run one codemode call; returns the result text and whether it is an error."""
    code = args.get("code")
    if not isinstance(code, str):
        return "python: code must be a string; not run", True
    timeout = args.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not timeout_ok(timeout):
        return f"python: timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}; not run", True
    return (
        run_code(
            code,
            timeout,
            cwd,
            out,
            vfs=vfs,
            mcp_client=mcp_client,
            cmd_manager=cmd_manager,
            inbox=inbox,
            extensions=extensions,
            ext_ctx=ext_ctx,
            cancel=cancel,
        ),
        False,
    )


@dataclass
class CodeResult:
    """Structured result of one Small Python codemode execution."""

    output: str
    text: str
    out_file: Path
    returncode: int
    duration_s: float
    timed_out: bool = False
    cancelled: bool = False
    worker_error: bool = False

    @property
    def ok(self) -> bool:
        """Return True if execution exited 0 without timeout, cancellation, or worker error."""
        return (
            self.returncode == 0
            and not self.timed_out
            and not self.cancelled
            and not self.worker_error
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this execution result to a JSON-compatible dictionary."""
        return {
            "output": self.output,
            "text": self.text,
            "out_file": str(self.out_file),
            "returncode": self.returncode,
            "duration_s": round(self.duration_s, 3),
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "worker_error": self.worker_error,
            "ok": self.ok,
        }


def exec_code(
    code: str,
    timeout: int,
    cwd: Path,
    out: Path,
    *,
    vfs: RioVfs | None = None,
    mcp_client: McpClient | None = None,
    cmd_manager: CmdManager | None = None,
    inbox: EventInbox | None = None,
    extensions: ExtensionRuntime | None = None,
    ext_ctx: ExtensionContext | None = None,
    cancel: threading.Event | None = None,
) -> CodeResult:
    """Execute ``code`` in a fresh Small Python runtime and return a structured ``CodeResult``.

    Full output stays in ``out``; ``timeout`` also bounds blocking OAFS reads;
    setting ``cancel`` stops the call.
    """
    started = time.monotonic()
    scope = CallScope(started + timeout, cancel if cancel is not None else threading.Event())
    finished = threading.Event()
    stopped = threading.Event()
    exit_code = 0
    killed = False
    worker_error = False
    owned_cmd = False
    owned_net = False
    cmds: CmdManager | None = cmd_manager
    nets: Any = None
    if vfs is None:
        from rio.cmd import CmdManager as _CmdManager
        from rio.mcp_client import McpClient as _McpClient
        from rio.net import NetManager as _NetManager
        from rio.vfs import RioVfs as _RioVfs

        client = mcp_client if mcp_client is not None else _McpClient({})
        owned_cmd = cmd_manager is None
        cmds = (
            cmd_manager
            if cmd_manager is not None
            else _CmdManager(
                cwd,
                out.parent,
                scratch_dir=inbox.run_dir / "scratch" if inbox is not None else None,
            )
        )
        owned_net = True
        nets = _NetManager()
        vfs = _RioVfs(
            cwd,
            client,
            cmds,
            inbox=inbox,
            extensions=extensions,
            ext_ctx=ext_ctx,
            net_manager=nets,
        )

    ensure_private_dir(out.parent)
    try:
        with (
            out.open("wb") as file,
            tempfile.TemporaryDirectory(prefix="rio-codemode-") as scratch,
        ):

            def _write(text: str) -> None:
                file.write(text.encode("utf-8", errors="replace"))
                file.flush()

            try:
                with small_python.Runtime(std=False, timeout=timeout, output=_write) as runtime:
                    rvfs = vfs
                    backend = extensions.backend() if extensions is not None else None
                    ws_backend = (
                        backend.workspace if backend is not None and ext_ctx is not None else None
                    )
                    if ws_backend is None:
                        runtime.mount(str(cwd.resolve()))
                    runtime.mount(scratch, "/tmp")
                    runtime.define("__rio_read__", lambda path: rvfs.read(path, scope))
                    runtime.define(
                        "__rio_exec__", lambda path, payload: rvfs.exec_write(path, payload, scope)
                    )
                    runtime.define(
                        "__rio_list__", lambda path: list_dir(path, cwd.resolve(), Path(scratch))
                    )
                    runtime["__rio_cwd__"] = str(cwd.resolve())
                    runtime["__rio_has_ws__"] = ws_backend is not None
                    if ws_backend is not None and ext_ctx is not None:
                        _ws = ws_backend
                        _ctx = ext_ctx
                        runtime.define(
                            "__rio_ws_read__",
                            lambda path: _ws.read(resolve_workspace_rel(path, cwd), _ctx),
                        )
                        runtime.define(
                            "__rio_ws_write__",
                            lambda path, data, append: _ws.write(
                                resolve_workspace_rel(path, cwd), data, append, _ctx
                            ),
                        )
                        runtime.define(
                            "__rio_ws_list__",
                            lambda path: _ws.list_dir(resolve_workspace_rel(path, cwd), _ctx),
                        )
                    else:
                        runtime.define("__rio_ws_read__", lambda _p: b"")
                        runtime.define("__rio_ws_write__", lambda _p, _d, _a: None)
                        runtime.define("__rio_ws_list__", lambda _p: [])
                    runtime.exec(_OPEN_BOOTSTRAP, "<rio-bootstrap>")
                    install_stdlib_shims(
                        runtime,
                        _write,
                        str(cwd.resolve()),
                        (lambda path: False)
                        if ws_backend is not None
                        else (lambda path: is_link(path, cwd.resolve(), Path(scratch))),
                    )
                    watcher = threading.Thread(
                        target=_watch_cancel,
                        args=(runtime, scope.cancel, finished, stopped),
                        name="rio-codemode-cancel",
                        daemon=True,
                    )
                    watcher.start()
                    try:
                        runtime.exec(code, "<codemode>")
                    except small_python.Error as exc:
                        exit_code = _handle_engine_error(exc, _write)
                    finally:
                        finished.set()
            except small_python.Timeout:
                killed = True
            except small_python.WorkerError as exc:
                worker_error = True
                if not stopped.is_set():
                    _write(f"WorkerError: {exc}\n")
    finally:
        if owned_net and nets is not None:
            nets.close()
        if owned_cmd and cmds is not None:
            cmds.close()

    seconds = time.monotonic() - started
    cancelled = stopped.is_set()
    if cancelled:
        status = f"[cancelled, {seconds:.1f}s]"
    elif killed:
        status = f"[killed after {timeout}s timeout]"
    elif worker_error:
        status = f"[worker error, {seconds:.1f}s]"
    else:
        status = f"[exit {exit_code}, {seconds:.1f}s]"
    shown = truncate_middle(out, MAX_OUTPUT_BYTES)
    text = (shown.rstrip("\n") + "\n" if shown.strip() else "") + status
    return CodeResult(
        output=shown,
        text=text,
        out_file=out,
        returncode=exit_code,
        duration_s=seconds,
        timed_out=killed,
        cancelled=cancelled,
        worker_error=worker_error,
    )


def run_code(
    code: str,
    timeout: int,
    cwd: Path,
    out: Path,
    *,
    vfs: RioVfs | None = None,
    mcp_client: McpClient | None = None,
    cmd_manager: CmdManager | None = None,
    inbox: EventInbox | None = None,
    extensions: ExtensionRuntime | None = None,
    ext_ctx: ExtensionContext | None = None,
    cancel: threading.Event | None = None,
) -> str:
    """Execute ``code`` in a fresh Small Python runtime; full output stays in ``out``.

    ``timeout`` also bounds blocking OAFS reads; setting ``cancel`` stops the call.
    """
    return exec_code(
        code,
        timeout,
        cwd,
        out,
        vfs=vfs,
        mcp_client=mcp_client,
        cmd_manager=cmd_manager,
        inbox=inbox,
        extensions=extensions,
        ext_ctx=ext_ctx,
        cancel=cancel,
    ).text


def _watch_cancel(
    runtime: small_python.Runtime,
    cancel: threading.Event,
    finished: threading.Event,
    stopped: threading.Event,
) -> None:
    """Kill the worker, and set ``stopped``, when ``cancel`` is set before the call finishes."""
    while not finished.is_set():
        if cancel.wait(0.1):
            if not finished.is_set():
                stopped.set()
                # small_python has no public interrupt; killing the worker ends exec() at once.
                process = getattr(runtime, "_process", None)
                if process is not None:
                    with suppress(OSError):
                        process.kill()
            return


def _handle_engine_error(exc: small_python.Error, write: Any) -> int:
    if exc.type == "SystemExit":
        code = getattr(exc.exception, "code", None)
        if code is None:
            return 0
        if isinstance(code, int) and not isinstance(code, bool):
            return code
        write(f"{code}\n")
        return 1
    location = f'File "{exc.filename}", line {exc.lineno}\n' if exc.filename else ""
    write(f"{location}{exc}\n")
    if exc.type in ("ImportError", "ModuleNotFoundError"):
        write(f"{IMPORT_HINT}\n")
    elif exc.type == "NameError":
        write(f"{NAME_ERROR_HINT}\n")
    return 1


def timeout_ok(
    timeout: int,
) -> Annotated[bool, Ensures(lambda timeout, result: result == (1 <= timeout <= 86_400))]:
    """Whether the model's ``timeout_s`` is within bounds: one second to one day."""
    return 1 <= timeout <= MAX_TIMEOUT_S


def window(
    size: int,
    limit: int,
) -> Annotated[
    tuple[int, ...],
    Requires(lambda size, limit: size >= 0 and limit >= 0),
    Ensures(lambda size, limit, result: len(result) == 2),
    Ensures(lambda size, limit, result: 0 <= result[0] <= result[1] <= size),
    Ensures(lambda size, limit, result: result[0] + size - result[1] <= limit or size <= limit),
    Ensures(lambda size, limit, result: size > limit or result == (size, size)),
]:
    """The bytes shown of ``size``: ``[0, head)`` and ``[tail, size)``, at most ``limit``."""
    if size <= limit:
        return size, size
    return limit // 2, size - limit // 2


def truncate_middle(path: Path, limit: int) -> str:
    """Return the file, or its head and tail with the omitted byte count and path."""
    size = path.stat().st_size
    head_end, tail_start = window(size, limit)
    with path.open("rb") as file:
        if head_end == size:
            return file.read().decode("utf-8", errors="replace")
        head = file.read(head_end)
        file.seek(tail_start)
        tail = file.read()
    note = f"\n[{size - limit} bytes omitted; full output: {path}]\n"
    return head.decode("utf-8", errors="replace") + note + tail.decode("utf-8", errors="replace")


# Bounded models for Tanny (`tanny check src/rio/tools.py`); the domains cover each bound.
timeout_model = Model(timeout_ok, domains={int: (-1, 0, 1, 2, 86_399, 86_400, 86_401)})
window_model = Model(window, domains={int: range(0, 8)})
