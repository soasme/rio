"""Codemode calls never outlive timeout_s, honour cancellation, and keep cwd under OAFS roots."""

from __future__ import annotations

import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import small_python

from rio import mcp, tools
from rio._util import terminate_process_group
from rio.net import NetManager

SUBMIT_AND_WAIT = """
with open("/cmd/clone", "r+") as f:
    f.write("exec sleep 30")
    n = f.read().strip()
print(open("/cmd/" + n + "/wait").read())
"""


def test_timeout_bounds_blocking_cmd_wait(tmp_path: Path) -> None:
    started = time.monotonic()
    out = tools.run_code(SUBMIT_AND_WAIT, 1, tmp_path, tmp_path / "out" / "0001.txt")
    assert time.monotonic() - started < 10
    assert "TimeoutError: /cmd/0/wait: still pending" in out


def test_cancel_stops_running_code(tmp_path: Path) -> None:
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    out = tools.run_code("while True:\n    pass\n", 60, tmp_path, tmp_path / "o.txt", cancel=cancel)
    assert time.monotonic() - started < 10
    assert out.endswith("]") and "[cancelled," in out


def test_cancel_interrupts_blocking_vfs_read(tmp_path: Path) -> None:
    cancel = threading.Event()
    threading.Timer(0.5, cancel.set).start()
    started = time.monotonic()
    out = tools.run_code(SUBMIT_AND_WAIT, 60, tmp_path, tmp_path / "o.txt", cancel=cancel)
    assert time.monotonic() - started < 10
    assert "[cancelled," in out


def test_workspace_under_oafs_root_is_not_virtual(tmp_path: Path) -> None:
    (tmp_path / "x.txt").write_text("workspace")
    with small_python.Runtime(std=False, timeout=5) as runtime:
        runtime.mount(str(tmp_path), "/mnt/c/proj")
        runtime.define("__rio_read__", lambda path: f"vfs:{path}")
        runtime.define("__rio_exec__", lambda path, payload: "")
        runtime.define("__rio_list__", lambda path: "")
        runtime["__rio_cwd__"] = "/mnt/c/proj"
        runtime.exec(tools._OPEN_BOOTSTRAP, "<rio-bootstrap>")
        assert runtime.eval('open("/mnt/c/proj/x.txt").read()') == "workspace"
        assert runtime.eval('open("/mnt/").read()') == "vfs:/mnt/"


def test_net_read_keeps_utf8_split_across_reads() -> None:
    nets = NetManager()
    try:
        cid = nets.clone("tcp", "announce 127.0.0.1!0").strip()
        port = int(nets.local("tcp", cid).strip().rsplit("!", 1)[1])
        peer = socket.create_connection(("127.0.0.1", port))
        sid = nets.listen("tcp", cid).strip()
        peer.sendall("é".encode()[:1])
        first = nets.read_data("tcp", sid)
        peer.sendall("é".encode()[1:])
        second = nets.read_data("tcp", sid)
        peer.close()
        assert first + second == "é"
    finally:
        nets.close()


def test_mcp_serve_honours_notifications_cancelled(tmp_path: Path) -> None:
    server = mcp.Server(tmp_path, tmp_path / "out", servers={})
    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "r")
    writer = io.StringIO()
    thread = threading.Thread(target=mcp.serve, args=(server, reader, writer))
    thread.start()
    call = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "python", "arguments": {"code": "while True:\n    pass\n"}},
    }
    ping = {"jsonrpc": "2.0", "id": 8, "method": "ping"}
    cancelled = {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": 7},
    }
    started = time.monotonic()
    os.write(write_fd, (json.dumps(call) + "\n" + json.dumps(ping) + "\n").encode())
    time.sleep(0.5)
    os.write(write_fd, (json.dumps(cancelled) + "\n").encode())
    os.close(write_fd)
    thread.join(timeout=20)
    assert not thread.is_alive()
    assert time.monotonic() - started < 15
    ids = [json.loads(line)["id"] for line in writer.getvalue().splitlines()]
    assert ids == [8]


def test_terminate_process_group_lets_members_clean_up(tmp_path: Path) -> None:
    marker = tmp_path / "cleaned"
    proc = subprocess.Popen(
        ["bash", "-c", f'trap "touch {marker}; exit 0" TERM; sleep 30 & wait'],
        start_new_session=True,
    )
    time.sleep(0.3)
    terminate_process_group(proc, grace_s=2)
    assert proc.wait(timeout=10) == 0
    assert marker.exists()


def test_rio_mcp_sigterm_reaps_cmd_jobs(tmp_path: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "rio", "mcp", "--cwd", str(tmp_path), "--out", str(tmp_path / "o")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    code = (
        'with open("/cmd/clone", "r+") as f:\n'
        '    f.write("exec echo $$ > pid.txt; sleep 60")\n'
        "    print(f.read().strip())\n"
    )
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "python", "arguments": {"code": code}},
    }
    proc.stdin.write(json.dumps(call) + "\n")
    proc.stdin.flush()
    text = json.loads(proc.stdout.readline())["result"]["content"][0]["text"]
    assert text.splitlines()[0] == "0"
    pid_file = tmp_path / "pid.txt"
    deadline = time.monotonic() + 5
    while not (pid_file.exists() and pid_file.read_text().strip()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    job_pid = int(pid_file.read_text())
    os.kill(job_pid, 0)  # the job is running
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=15)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(job_pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError(f"/cmd job {job_pid} survived SIGTERM to rio mcp")
