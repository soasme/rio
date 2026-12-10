"""Programmatic example: run a headless agent CLI with streaming JSON events."""

from __future__ import annotations

import json
import sys
from typing import Any

import rio


def main() -> None:
    task = " ".join(sys.argv[1:]) or "List the files in this directory and summarize README.md."

    def _on_event(event: dict[str, Any]) -> None:
        print(json.dumps(event), flush=True)

    result = rio.run(
        task,
        agent="claude",
        output_format="json",
        on_event=_on_event,
    )
    print(json.dumps(result.to_dict()), flush=True)
    if not result.ok:
        raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
