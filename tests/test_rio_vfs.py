"""Plan-9 virtual filesystem via open('/rio/...') inside Small Python codemode."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from rio import tools
from rio.mcp_client import McpClient, McpServerConfig

FAKE_STDIO_MCP = """
import json, sys
for line in sys.stdin:
    if not line.strip():
        continue
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}}
    elif method == "tools/list":
        result = {
            "tools": [
                {
                    "name": "add",
                    "description": "Add two integers\\nExtra detail line",
                    "inputSchema": {
                        "type": "object",
                        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                    },
                }
            ]
        }
    elif method == "tools/call":
        args = msg["params"]["arguments"]
        result = {"structuredContent": {"sum": args["a"] + args["b"]}, "content": []}
    else:
        result = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\\n")
    sys.stdout.flush()
"""


def test_only_builtins_zero_custom_globals(tmp_path: Path) -> None:
    out = tools.run_code(
        'print(sorted(k for k in globals() if not k.startswith("__")))',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("['open']\n[exit 0, ")


def test_progressive_disclosure_root_and_fs(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / "sub" / "nested.py").write_text("x = 1\n")
    (proj / "alpha.txt").write_text("ok\n")
    out = tools.run_code(
        'root = open("/rio/").read()\n'
        'assert "/rio/fs/" in root and "/rio/cmd/" in root and "/rio/mcp/" in root\n'
        'assert "/rio/skills/" in root\n'
        'print("ROOT:", open("/rio/fs/").read().strip().replace("\\n", ","))\n'
        'print("SUB:", open("/rio/fs/sub").read().strip())\n'
        'print("FILE:", open("alpha.txt").read().strip())\n',
        5,
        proj,
        tmp_path / "o.txt",
    )
    assert out.startswith("ROOT: sub/,alpha.txt\nSUB: nested.py\nFILE: ok\n[exit 0, ")


def test_mcp_progressive_disclosure_and_rpc_via_open(tmp_path: Path) -> None:
    script = tmp_path / "calc_mcp.py"
    script.write_text(FAKE_STDIO_MCP, encoding="utf-8")
    client = McpClient({"calc": McpServerConfig(command=sys.executable, args=[str(script)])})
    try:
        out = tools.run_code(
            'assert open("/rio/mcp/").read().strip() == "calc/"\n'
            'listing = open("/rio/mcp/calc/").read()\n'
            'assert "add\\tAdd two integers" in listing\n'
            'spec = open("/rio/mcp/calc/add").read()\n'
            'assert "input_schema:" in spec\n'
            'with open("/rio/mcp/calc/add", "r+") as f:\n'
            '    f.write(repr({"a": 20, "b": 22}))\n'
            "    r1 = eval(f.read())\n"
            'with open("/rio/mcp/calc/add", "r+") as f:\n'
            '    f.write(\'{"a": 3, "b": 4}\')\n'
            "    r2 = eval(f.read())\n"
            'print(r1["sum"], r2["sum"])\n',
            10,
            tmp_path,
            tmp_path / "o.txt",
            mcp_client=client,
        )
        assert out.startswith("42 7\n[exit 0, ")
    finally:
        client.close()


def test_local_skills_via_open(tmp_path: Path) -> None:
    skill = tmp_path / ".agents" / "skills" / "review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Code review rules\n---\nCheck edge cases.\n",
        encoding="utf-8",
    )
    out = tools.run_code(
        'idx = open("/rio/skills/").read()\n'
        'assert "local/review/SKILL.md\\tCode review rules" in idx\n'
        'body = open("/rio/skills/local/review/SKILL.md").read()\n'
        "print(body.splitlines()[-1])\n",
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("Check edge cases.\n[exit 0, ")


def test_vfs_rejects_traversal_and_readonly_writes(tmp_path: Path) -> None:
    out = tools.run_code(
        'for bad in ("/rio/fs/../etc", "/rio/mcp/../fs"):\n'
        "    try:\n"
        "        open(bad).read()\n"
        '        raise AssertionError("should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        'for ro in ("/rio/", "/rio/fs/", "/rio/mcp/", "/rio/skills/"):\n'
        "    try:\n"
        '        with open(ro, "r+") as f:\n'
        '            f.write("{}")\n'
        "            f.read()\n"
        '        raise AssertionError("should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        "try:\n"
        '    open("/rio/mcp/").write("x")\n'
        '    raise AssertionError("should fail")\n'
        "except PermissionError:\n"
        "    pass\n"
        'print("guard-ok")\n',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("guard-ok\n[exit 0, ")


def test_async_cmd_parallel_submit_wait_and_timeout(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    out = tools.run_code(
        'with open("/rio/cmd", "r+") as f:\n'
        '    f.write("echo one; exit 0")\n'
        "    j1 = f.read().strip()\n"
        'with open("/rio/cmd", "r+") as f:\n'
        '    f.write("echo err >&2; exit 3")\n'
        "    j2 = f.read().strip()\n"
        'assert j1 == "/rio/cmd/0001" and j2 == "/rio/cmd/0002"\n'
        'w1 = open(j1 + "/wait").read()\n'
        'w2 = open(j2 + "/wait").read()\n'
        'assert w1.startswith("one\\n[exit 0, ")\n'
        'assert w2.startswith("err\\n[exit 3, ")\n'
        'listing = open("/rio/cmd/").read()\n'
        'assert "0001\\texited 0" in listing and "0002\\texited 3" in listing\n'
        'with open("/rio/cmd", "r+") as f:\n'
        '    f.write(repr({"command": "echo start; sleep 30", "timeout_s": 1}))\n'
        "    j3 = f.read().strip()\n"
        'w3 = open(j3 + "/wait").read()\n'
        'assert w3 == "start\\n[killed after 1s timeout]\\n"\n'
        'print("cmd-ok")\n',
        10,
        proj,
        tmp_path / "o.txt",
    )
    assert out.startswith("cmd-ok\n[exit 0, ")


def test_async_cmd_persists_across_mcp_calls_and_can_be_cancelled(tmp_path: Path) -> None:
    from rio.mcp import Server

    server = Server(tmp_path, tmp_path / "out")
    try:
        r1 = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            'with open("/rio/cmd", "r+") as f:\n'
                            '    f.write("sleep 30")\n'
                            "    print(f.read().strip())\n"
                        )
                    },
                },
            }
        )
        assert r1 is not None
        job_path = r1["result"]["content"][0]["text"].splitlines()[0]
        assert job_path == "/rio/cmd/0001"

        r2 = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            f'assert open("{job_path}/status").read().strip() == "running"\n'
                            f'with open("{job_path}/ctl", "w") as f:\n'
                            '    f.write("kill")\n'
                            f'print(open("{job_path}/status").read().strip())\n'
                        )
                    },
                },
            }
        )
        assert r2 is not None
        assert r2["result"]["content"][0]["text"].startswith("cancelled\n[exit 0, ")
    finally:
        server.close()


def test_vfs_docs_progressive_disclosure_and_readonly(tmp_path: Path) -> None:
    out = tools.run_code(
        'root = open("/rio/").read()\n'
        'assert "/rio/docs/" in root, root\n'
        'index = open("/rio/docs/").read()\n'
        'assert "protocols/extensions.md\\tExtensions API (v1)" in index, index\n'
        'assert "protocols/codemode.md\\tSmall Python Codemode" in index, index\n'
        'sub = open("/rio/docs/protocols/").read()\n'
        'assert "extensions.md\\tExtensions API (v1)" in sub, sub\n'
        'full = open("/rio/docs/protocols/extensions.md").read()\n'
        'shorthand = open("/rio/docs/extensions").read()\n'
        'no_ext = open("/rio/docs/protocols/extensions").read()\n'
        "assert full == shorthand == no_ext\n"
        'assert "ExtensionAPI" in full\n'
        'for bad in ("/rio/docs/../README.md", "/rio/docs/protocols/../../pyproject.toml"):\n'
        "    try:\n"
        "        open(bad).read()\n"
        '        raise AssertionError("traversal should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        "try:\n"
        '    with open("/rio/docs/extensions", "w") as f:\n'
        '        f.write("nope")\n'
        '    raise AssertionError("write should fail")\n'
        "except PermissionError:\n"
        "    pass\n"
        'print("docs-ok")\n',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("docs-ok\n[exit 0, ")


def test_vfs_plan9_proc_inspect_stop_start_and_wait(tmp_path: Path) -> None:
    cwd_str = str(tmp_path.resolve())
    code = (
        'assert "/rio/proc/" in open("/rio/").read()\n'
        'assert "(no processes)" in open("/rio/proc/").read()\n'
        # Start a short-lived job and inspect via Plan 9 /rio/proc/<pid>/
        'with open("/rio/cmd", "r+") as f:\n'
        '    f.write("echo hello-proc; exit 0")\n'
        "    job = f.read().strip()\n"
        "summary = open(job).read()\n"
        "pid = [x[5:] for x in summary.splitlines() if x.startswith('pid: ')][0]\n"
        'assert f"/rio/proc/{pid}/" in summary\n'
        'listing = open("/rio/proc/").read()\n'
        "assert pid in listing\n"
        'files = open(f"/rio/proc/{pid}/").read().splitlines()\n'
        'for name in ("args", "ctl", "cwd", "fd", "note", "notepg", "output", "status", "wait"):\n'
        "    assert name in files, files\n"
        'wait_line = open(f"/rio/proc/{pid}/wait").read().strip()\n'
        "parts = wait_line.split(' ', 2)\n"
        "assert parts[0] == pid and parts[2] == \"''\", wait_line\n"
        'status_fields = open(f"/rio/proc/{pid}/status").read().strip().split()\n'
        "assert len(status_fields) == 7, status_fields\n"
        'assert status_fields[2] == "Exited", status_fields\n'
        'assert status_fields[5] == pid and status_fields[6] == "0001"\n'
        'assert open(f"/rio/proc/{pid}/args").read().strip() == "echo hello-proc; exit 0"\n'
        f'assert open(f"/rio/proc/{{pid}}/cwd").read().strip() == {cwd_str!r}\n'
        'fd_text = open(f"/rio/proc/{pid}/fd").read()\n'
        'assert "0 r " in fd_text and "1 w " in fd_text and "2 w " in fd_text\n'
        'assert "hello-proc" in open(f"/rio/proc/{pid}/output").read()\n'
        # Non-zero exit wait record
        'with open("/rio/cmd", "r+") as f:\n'
        '    f.write("exit 7")\n'
        "    job2 = f.read().strip()\n"
        "pid2 = [x[5:] for x in open(job2).read().splitlines() if x.startswith('pid: ')][0]\n"
        'assert open(f"/rio/proc/{pid2}/wait").read().strip().endswith("\'exit 7\'")\n'
        # Stop / waitstop / start / killgrp via /rio/proc/<pid>/ctl
        'with open("/rio/cmd", "r+") as f:\n'
        '    f.write("sleep 30")\n'
        "    job3 = f.read().strip()\n"
        "pid3 = [x[5:] for x in open(job3).read().splitlines() if x.startswith('pid: ')][0]\n"
        'with open(f"/rio/proc/{pid3}/ctl", "r+") as f:\n'
        '    f.write("stop")\n'
        '    assert f.read().strip() == "Stopped"\n'
        'assert open(f"/rio/proc/{pid3}/status").read().split()[2] == "Stopped"\n'
        'with open(f"/rio/proc/{pid3}/ctl", "r+") as f:\n'
        '    f.write("waitstop")\n'
        '    assert f.read().strip() == "Stopped"\n'
        'with open(f"/rio/proc/{pid3}/ctl", "r+") as f:\n'
        '    f.write("start")\n'
        '    assert f.read().strip() == "Running"\n'
        'with open(f"/rio/proc/{pid3}/ctl", "r+") as f:\n'
        '    f.write("killgrp")\n'
        '    assert f.read().strip() == "Cancelled"\n'
        'assert "\'killed\'" in open(f"/rio/proc/{pid3}/wait").read()\n'
        'print("proc-ctl-ok")\n'
    )
    out = tools.run_code(code, 10, tmp_path, tmp_path / "o.txt")
    assert out.startswith("proc-ctl-ok\n[exit 0, "), out


def test_vfs_plan9_proc_notes_isolation_and_permissions(tmp_path: Path) -> None:
    import os

    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionError

    # Extensions cannot mount reserved /rio/proc/ namespace.
    rt = ExtensionRuntime()
    with pytest.raises(ExtensionError, match="reserved /rio/proc/"):
        rt.load_setup(
            "bad_proc",
            lambda rio: rio.register_vfs("proc", description="hijack", read=lambda *_: ""),
        )

    foreign_pid = os.getpid()
    code = (
        # Deliver SIGTERM via /rio/proc/<pid>/notepg to a trapping script
        'with open("/rio/cmd", "r+") as f:\n'
        "    f.write(\"trap 'echo GOT_TERM; exit 42' TERM; echo READY; sleep 30 & wait $!\")\n"
        "    job = f.read().strip()\n"
        "pid = [x[5:] for x in open(job).read().splitlines() if x.startswith('pid: ')][0]\n"
        # Wait briefly until bash installs trap and prints READY
        "for _ in range(200):\n"
        '    if "READY" in open(f"/rio/proc/{pid}/output").read():\n'
        "        break\n"
        'with open(f"/rio/proc/{pid}/notepg", "r+") as f:\n'
        '    f.write("terminate")\n'
        "    posted = f.read().strip()\n"
        'assert posted.startswith("posted terminate to pgrp "), posted\n'
        'wait_out = open(f"/rio/proc/{pid}/wait").read().strip()\n'
        "assert \"'exit 42'\" in wait_out or \"'killed'\" in wait_out, wait_out\n"
        'assert "terminate" in open(f"/rio/proc/{pid}/note").read()\n'
        # Foreign host PIDs must never be visible or controllable
        f'for bad_pid in ("1", "{foreign_pid}", "notapid"):\n'
        "    try:\n"
        '        open(f"/rio/proc/{bad_pid}/status").read()\n'
        '        raise AssertionError("foreign pid should fail")\n'
        "    except FileNotFoundError:\n"
        "        pass\n"
        # Read-only files reject writes; write-only ctl/notepg reject reads
        'for ro in ("/rio/proc", f"/rio/proc/{pid}/status", f"/rio/proc/{pid}/args"):\n'
        "    try:\n"
        '        with open(ro, "w") as f:\n'
        '            f.write("x")\n'
        '        raise AssertionError("ro write should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        'for wo in (f"/rio/proc/{pid}/ctl", f"/rio/proc/{pid}/notepg"):\n'
        "    try:\n"
        "        open(wo).read()\n"
        '        raise AssertionError("wo read should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        'print("proc-notes-ok")\n'
    )
    out = tools.run_code(code, 10, tmp_path, tmp_path / "o.txt")
    assert out.startswith("proc-notes-ok\n[exit 0, "), out


def test_vfs_plan9_net_tcp_udp_cs_dns_and_http(tmp_path: Path) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class _HelloHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            body = f"hello:{self.path}".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), _HelloHandler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        code = (
            'assert "/rio/net/" in open("/rio/").read()\n'
            'assert "tcp/" in open("/rio/net/").read()\n'
            # Plan 9 cs and dns lookups
            'with open("/rio/net/cs", "r+") as f:\n'
            f'    f.write("tcp!127.0.0.1!{port}")\n'
            f'    assert "/rio/net/tcp/clone 127.0.0.1!{port}" in f.read()\n'
            'with open("/rio/net/dns", "r+") as f:\n'
            '    f.write("localhost a")\n'
            '    assert "localhost ip 127.0.0.1" in f.read()\n'
            # Plan 9 TCP client talking HTTP/1.1 via clone -> ctl -> data -> hangup
            'cid = open("/rio/net/tcp/clone").read().strip()\n'
            'assert "ctl" in open(f"/rio/net/tcp/{cid}/").read().splitlines()\n'
            'with open(f"/rio/net/tcp/{cid}/ctl", "w") as f:\n'
            f'    f.write("connect 127.0.0.1!{port}")\n'
            'assert open(f"/rio/net/tcp/{cid}/status").read().startswith("Established ")\n'
            f'assert open(f"/rio/net/tcp/{{cid}}/remote").read().strip() == "127.0.0.1!{port}"\n'
            'with open(f"/rio/net/tcp/{cid}/data", "w") as f:\n'
            '    f.write("GET /plan9 HTTP/1.1\\r\\n"'
            ' "Host: localhost\\r\\nConnection: close\\r\\n\\r\\n")\n'
            'resp = open(f"/rio/net/tcp/{cid}/data").read()\n'
            'assert "200 OK" in resp and "hello:/plan9" in resp, resp\n'
            'with open(f"/rio/net/tcp/{cid}/ctl", "w") as f:\n'
            '    f.write("hangup")\n'
            'assert open(f"/rio/net/tcp/{cid}/status").read().strip().startswith("Closed")\n'
            # Plan 9 TCP announce + connect + listen + data exchange inside one script
            'with open("/rio/net/tcp/clone", "r+") as f:\n'
            '    f.write("announce *!0")\n'
            "    lid = f.read().strip()\n"
            'listen_addr = open(f"/rio/net/tcp/{lid}/local").read().strip()\n'
            'assert listen_addr.startswith("127.0.0.1!"), listen_addr\n'
            'with open("/rio/net/tcp/clone", "r+") as f:\n'
            '    f.write(f"connect {listen_addr}")\n'
            "    peer_c = f.read().strip()\n"
            'peer_s = open(f"/rio/net/tcp/{lid}/listen").read().strip()\n'
            'with open(f"/rio/net/tcp/{peer_c}/data", "w") as f:\n'
            '    f.write("ping-tcp")\n'
            'assert open(f"/rio/net/tcp/{peer_s}/data").read() == "ping-tcp"\n'
            'with open(f"/rio/net/tcp/{peer_s}/data", "w") as f:\n'
            '    f.write("pong-tcp")\n'
            'assert open(f"/rio/net/tcp/{peer_c}/data").read() == "pong-tcp"\n'
            # Plan 9 UDP announce + connect + datagram exchange
            'with open("/rio/net/udp/clone", "r+") as f:\n'
            '    f.write("announce 127.0.0.1!0")\n'
            "    u_srv = f.read().strip()\n"
            'u_addr = open(f"/rio/net/udp/{u_srv}/local").read().strip()\n'
            'with open("/rio/net/udp/clone", "r+") as f:\n'
            '    f.write(f"connect {u_addr}")\n'
            "    u_cli = f.read().strip()\n"
            'with open(f"/rio/net/udp/{u_cli}/data", "w") as f:\n'
            '    f.write("udp-dgram")\n'
            'assert open(f"/rio/net/udp/{u_srv}/data").read() == "udp-dgram"\n'
            'print("net-ok")\n'
        )
        out = tools.run_code(code, 10, tmp_path, tmp_path / "o.txt")
        assert out.startswith("net-ok\n[exit 0, "), out
    finally:
        srv.shutdown()
        srv.server_close()


def test_vfs_plan9_net_policy_metadata_block_and_permissions(tmp_path: Path) -> None:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionError
    from rio.net import NetManager, NetPolicy

    # Extensions cannot mount reserved /rio/net/ namespace.
    rt = ExtensionRuntime()
    with pytest.raises(ExtensionError, match="reserved /rio/net/"):
        rt.load_setup(
            "bad_net",
            lambda rio: rio.register_vfs("net", description="hijack", read=lambda *_: ""),
        )

    # Default policy blocks cloud metadata IP, non-loopback bind, and respects allow/deny lists.
    nm = NetManager()
    try:
        with pytest.raises(PermissionError, match="metadata"):
            nm.clone("tcp", "connect 169.254.169.254!80")
        with pytest.raises(PermissionError, match="metadata"):
            nm.cs("tcp!metadata.google.internal!80")
        with pytest.raises(PermissionError, match="non-loopback"):
            nm.clone("tcp", "announce 0.0.0.0!0")
    finally:
        nm.close()

    disabled = NetManager(NetPolicy(enabled=False))
    with pytest.raises(PermissionError, match="disabled"):
        disabled.clone("tcp")
    disabled.close()

    allow_only = NetManager(NetPolicy(allow_hosts=["127.0.0.1"]))
    try:
        with pytest.raises(PermissionError, match="allow_hosts"):
            allow_only.cs("tcp!example.com!80")
    finally:
        allow_only.close()

    # Inside Small Python, read-only net paths reject writes and write-only ctl rejects reads.
    code = (
        'cid = open("/rio/net/tcp/clone").read().strip()\n'
        'for ro in ("/rio/net", "/rio/net/tcp", f"/rio/net/tcp/{cid}/status"):\n'
        "    try:\n"
        '        with open(ro, "w") as f:\n'
        '            f.write("x")\n'
        '        raise AssertionError("ro write should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        "try:\n"
        '    open(f"/rio/net/tcp/{cid}/ctl").read()\n'
        '    raise AssertionError("ctl read should fail")\n'
        "except PermissionError:\n"
        "    pass\n"
        'print("net-policy-ok")\n'
    )
    out = tools.run_code(code, 10, tmp_path, tmp_path / "o.txt")
    assert out.startswith("net-policy-ok\n[exit 0, "), out
