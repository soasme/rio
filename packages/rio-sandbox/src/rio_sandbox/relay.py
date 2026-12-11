"""Run a command with a loopback port forwarded to a unix socket.

Used inside bubblewrap, where a command with a ``net`` host list has its own
network namespace with only loopback: ``127.0.0.1:PORT`` here reaches the
host-side proxy through ``SOCKET``. Standard library only, run with ``python -I``.

Usage: ``python -I relay.py SOCKET PORT COMMAND...``
"""

from __future__ import annotations

import select
import socket
import subprocess
import sys
import threading


def _pump(a: socket.socket, b: socket.socket) -> None:
    socks = [a, b]
    try:
        while True:
            readable, _, _ = select.select(socks, [], [])
            for src in readable:
                data = src.recv(65536)
                if not data:
                    return
                (b if src is a else a).sendall(data)
    except OSError:
        return
    finally:
        a.close()
        b.close()


def _serve(listener: socket.socket, path: str) -> None:
    while True:
        conn, _ = listener.accept()
        try:
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.connect(path)
        except OSError:
            conn.close()
            continue
        threading.Thread(target=_pump, args=(conn, upstream), daemon=True).start()


def main(argv: list[str]) -> int:
    path, port, command = argv[0], int(argv[1]), argv[2:]
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen()
    threading.Thread(target=_serve, args=(listener, path), daemon=True).start()
    code = subprocess.call(command)
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
