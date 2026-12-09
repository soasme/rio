"""Function contracts for ``rio.tools.timeout_ok`` and ``rio.tools.window``.

Mirrors the inline annotations in ``src/rio/tools.py`` with a top-level
``temporal_typing`` import so Tanny exhaustively verifies both contracts even
while ``src/rio/tools.py`` wraps its import in an ``ImportError`` stub for
runtime builds without ``temporal-typing``.

Expected:
    timeout_model: PASS
    window_model: PASS
"""

from __future__ import annotations

from typing import Annotated

from temporal_typing import Ensures, Model, Requires

MAX_TIMEOUT_S = 86_400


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


timeout_model = Model(timeout_ok, domains={int: (-1, 0, 1, 2, 86_399, 86_400, 86_401)})
window_model = Model(window, domains={int: range(0, 8)})
