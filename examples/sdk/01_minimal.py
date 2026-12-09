"""Minimal programmatic example: run Small Python with Plan 9 OAFS v1 mounted at /."""

from __future__ import annotations

import tempfile
from pathlib import Path

from rio import tools


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="rio-sdk-") as tmp:
        out_file = Path(tmp) / "0001.txt"
        result = tools.run_code(
            'print(open("/").read().splitlines()[0])\n'
            'print("osversion:", open("/dev/osversion").read().strip())\n'
            'print("manifest:", open("/srv/oafs").read().strip())\n',
            timeout=10,
            cwd=Path.cwd(),
            out=out_file,
        )
        print(result)


if __name__ == "__main__":
    main()
