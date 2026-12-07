"""Rio's one tool: run core Python 3 code in Small Python with a model-chosen timeout."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Annotated, Any

import small_python
from temporal_typing import Ensures, Model, Requires

from rio.mcp_client import McpClient

DEFAULT_TIMEOUT_S = 120
MAX_TIMEOUT_S = 86_400
MAX_OUTPUT_BYTES = 40_000

IMPORT_HINT = (
    "Small Python provides core Python 3 language features and builtins only (no stdlib imports)."
)

PYTHON = {
    "name": "python",
    "description": (
        "Run Python 3 code in Small Python (core Python 3 language features and builtins only; "
        "no stdlib imports). open() accesses files in the working directory and a fresh per-call "
        "/tmp. Call mcp_tools(query=''), mcp_call(name, args=None), mcp_skills(query=''), and "
        "mcp_read_skill(server, uri) for configured MCP servers. Execution stops after timeout_s "
        "seconds (default 120). Long output shows its head and tail with the path of the full "
        "output."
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
    mcp_client: McpClient | None = None,
) -> tuple[str, bool]:
    """Validate and run one codemode call; returns the result text and whether it is an error."""
    code = args.get("code")
    if not isinstance(code, str):
        return "python: code must be a string; not run", True
    timeout = args.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not timeout_ok(timeout):
        return f"python: timeout_s must be an integer from 1 to {MAX_TIMEOUT_S}; not run", True
    return run_code(code, timeout, cwd, out, mcp_client=mcp_client), False


def run_code(
    code: str,
    timeout: int,
    cwd: Path,
    out: Path,
    *,
    mcp_client: McpClient | None = None,
) -> str:
    """Execute ``code`` in a fresh Small Python runtime; full output stays in ``out``."""
    started = time.monotonic()
    exit_code = 0
    killed = False
    worker_error = False
    client = mcp_client if mcp_client is not None else McpClient({})

    with (
        out.open("wb") as file,
        tempfile.TemporaryDirectory(prefix="rio-codemode-") as scratch,
    ):

        def _write(text: str) -> None:
            file.write(text.encode("utf-8", errors="replace"))
            file.flush()

        try:
            with small_python.Runtime(std=False, timeout=timeout, output=_write) as runtime:
                runtime.mount(str(cwd.resolve()))
                runtime.mount(scratch, "/tmp")
                runtime.define("mcp_tools", client.tools)
                runtime.define("mcp_call", client.call)
                runtime.define("mcp_skills", client.skills)
                runtime.define("mcp_read_skill", client.read_skill)
                try:
                    runtime.exec(code, "<codemode>")
                except small_python.Error as exc:
                    exit_code = _handle_engine_error(exc, _write)
        except small_python.Timeout:
            killed = True
        except small_python.WorkerError as exc:
            worker_error = True
            _write(f"WorkerError: {exc}\n")

    seconds = time.monotonic() - started
    if killed:
        status = f"[killed after {timeout}s timeout]"
    elif worker_error:
        status = f"[worker error, {seconds:.1f}s]"
    else:
        status = f"[exit {exit_code}, {seconds:.1f}s]"
    shown = truncate_middle(out, MAX_OUTPUT_BYTES)
    return (shown.rstrip("\n") + "\n" if shown.strip() else "") + status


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
