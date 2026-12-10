"""Minimal programmatic example: run Small Python with Plan 9 OAFS v1 mounted at /."""

from __future__ import annotations

import rio


def main() -> None:
    result = rio.exec_code(
        'print(open("/").read())\n'
        'print("time:", open("/dev/time").read().strip())\n'
        'print("files:", open(".").read().split())\n',
        timeout_s=10,
    )
    print(result.text)


if __name__ == "__main__":
    main()
