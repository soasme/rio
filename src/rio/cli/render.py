"""Human transcript: one printed entry per transcript item."""

from __future__ import annotations

import sys
from typing import Any, TextIO

OUTPUT_CHARS = 4_000


def render(item: dict[str, Any], out: TextIO | None = None, err: TextIO | None = None) -> None:
    """Print replies and commands to stdout, and harness lines to stderr."""
    out = out or sys.stdout
    err = err or sys.stderr
    if "user" in item:
        print(f"> {item['user']}\n", file=out)
    elif "assistant" in item:
        print(f"{item['assistant']}\n", file=out)
    elif "bash" in item:
        output = str(item.get("output", ""))
        if len(output) > OUTPUT_CHARS:
            output = f"[{len(output) - OUTPUT_CHARS} chars hidden]\n" + output[-OUTPUT_CHARS:]
        print(f"$ {item['bash']}\n{output}\n", file=out)
    else:
        for key, value in item.items():
            print(f"[{key}] {value}", file=err)
    out.flush()
