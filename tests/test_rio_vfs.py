"""Plan 9-style virtual filesystem via open() inside Small Python codemode."""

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


def test_directory_reads_list_workspace_and_tmp(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / "empty").mkdir()
    (proj / "sub" / "nested.py").write_text("x = 1\n")
    (proj / "alpha.txt").write_text("ok\n")
    out = tools.run_code(
        'root = open("/").read()\n'
        'assert root == "dev/\\nenv/\\ncmd/\\nnet/\\nmnt/\\ntmp/\\n", root\n'
        'print("WS:", open(".").read().strip().replace("\\n", ","))\n'
        'print("SUB:", open("sub").read().strip())\n'
        'print("ABS:", open("' + str(proj.resolve()) + '/sub/").read().strip())\n'
        'assert open("empty").read() == ""\n'
        'assert open("/tmp").read() == ""\n'
        'for name in ("b.txt", "a.txt"):\n'
        '    with open("/tmp/" + name, "w") as f:\n'
        '        f.write("t")\n'
        'print("TMP:", open("/tmp/").read().strip().replace("\\n", ","))\n'
        'print("FILE:", open("alpha.txt").read().strip())\n',
        5,
        proj,
        tmp_path / "o.txt",
    )
    assert out.startswith(
        "WS: alpha.txt,empty/,sub/\nSUB: nested.py\nABS: nested.py\n"
        "TMP: a.txt,b.txt\nFILE: ok\n[exit 0, "
    ), out


def test_directory_listing_rejects_traversal_outside_workspace(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    (tmp_path / "secret").mkdir()
    out = tools.run_code(
        'for bad in ("..", "../secret", "/tmp/..", "/tmp/../../"):\n'
        "    try:\n"
        "        open(bad).read()\n"
        '        raise AssertionError("should fail: " + bad)\n'
        "    except PermissionError:\n"
        "        pass\n"
        'print("traversal-ok")\n',
        5,
        proj,
        tmp_path / "o.txt",
    )
    assert out.startswith("traversal-ok\n[exit 0, "), out


def test_mcp_progressive_disclosure_and_rpc_via_open(tmp_path: Path) -> None:
    script = tmp_path / "calc_mcp.py"
    script.write_text(FAKE_STDIO_MCP, encoding="utf-8")
    client = McpClient({"calc": McpServerConfig(command=sys.executable, args=[str(script)])})
    try:
        out = tools.run_code(
            'assert open("/mnt/mcp/").read().strip() == "calc/"\n'
            'assert open("/mnt/mcp/calc/").read() == "add\\n"\n'
            'spec = open("/mnt/mcp/calc/add").read()\n'
            'assert "input_schema:" in spec\n'
            'with open("/mnt/mcp/calc/add", "r+") as f:\n'
            '    f.write(repr({"a": 20, "b": 22}))\n'
            "    r1 = eval(f.read())\n"
            'with open("/mnt/mcp/calc/add", "r+") as f:\n'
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
        'idx = open("/mnt/skills/").read()\n'
        'assert "local/review/SKILL.md\\tCode review rules" in idx\n'
        'body = open("/mnt/skills/local/review/SKILL.md").read()\n'
        "print(body.splitlines()[-1])\n",
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("Check edge cases.\n[exit 0, ")


def test_vfs_rejects_traversal_and_readonly_writes(tmp_path: Path) -> None:
    out = tools.run_code(
        'for bad in ("/dev/../etc", "/mnt/mcp/../dev"):\n'
        "    try:\n"
        "        open(bad).read()\n"
        '        raise AssertionError("should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        'for ro in ("/", "/dev/", "/cmd/", "/mnt/mcp/", "/mnt/skills/", "/mnt/inbox"):\n'
        "    try:\n"
        '        with open(ro, "r+") as f:\n'
        '            f.write("{}")\n'
        "            f.read()\n"
        '        raise AssertionError("should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        "try:\n"
        '    open("/mnt/mcp/").write("x")\n'
        '    raise AssertionError("should fail")\n'
        "except PermissionError:\n"
        "    pass\n"
        'print("guard-ok")\n',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("guard-ok\n[exit 0, ")


def test_cmd_clone_exec_data_stderr_wait_and_status(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "sub").mkdir(parents=True)
    out = tools.run_code(
        'assert open("/cmd/").read() == "clone\\n"\n'
        'n0 = open("/cmd/clone").read()\n'
        'assert n0 == "0\\n", n0\n'
        'assert open("/cmd/0/").read() == "ctl\\ndata\\nstderr\\nstatus\\nwait\\n"\n'
        'assert open("/cmd/0/status").read().split()[:3] == ["cmd/0", "0", "Open"]\n'
        'with open("/cmd/0/ctl", "w") as f:\n'
        '    f.write("dir sub\\nexec pwd; echo err >&2")\n'
        'with open("/cmd/clone", "r+") as f:\n'
        '    f.write("exec echo two; exit 3")\n'
        "    n1 = f.read().strip()\n"
        'assert n1 == "1", n1\n'
        'assert open("/cmd/0/data").read().strip().endswith("/sub")\n'
        'assert open("/cmd/0/stderr").read() == "err\\n"\n'
        'w0 = open("/cmd/0/wait").read()\n'
        "assert w0.endswith(\" ''\\n\"), w0\n"
        'assert open("/cmd/1/data").read() == "two\\n"\n'
        'assert open("/cmd/1/stderr").read() == ""\n'
        'w1 = open("/cmd/1/wait").read()\n'
        'assert w1.split()[1:3] == ["0", "0"] and w1.endswith(" \'exit 3\'\\n"), w1\n'
        'st = open("/cmd/1/status").read().split()\n'
        'assert st[0] == "cmd/1" and st[2] == "Done" and st[4] == "echo", st\n'
        'assert open("/cmd/").read() == "clone\\n0/\\n1/\\n"\n'
        'print("cmd-ok")\n',
        10,
        proj,
        tmp_path / "o.txt",
    )
    assert out.startswith("cmd-ok\n[exit 0, "), out


def test_cmd_dir_outside_workspace_and_bad_ctl_are_rejected(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    out = tools.run_code(
        'n = open("/cmd/clone").read().strip()\n'
        'for msg in ("dir ..", "dir /etc"):\n'
        "    try:\n"
        '        with open("/cmd/" + n + "/ctl", "w") as f:\n'
        "            f.write(msg)\n"
        '        raise AssertionError("should fail: " + msg)\n'
        "    except PermissionError:\n"
        "        pass\n"
        "try:\n"
        '    open("/cmd/" + n + "/wait").read()\n'
        '    raise AssertionError("wait before exec should fail")\n'
        "except OSError:\n"
        "    pass\n"
        "try:\n"
        '    with open("/cmd/" + n + "/ctl", "w") as f:\n'
        '        f.write("frob")\n'
        '    raise AssertionError("unknown verb should fail")\n'
        "except ValueError:\n"
        "    pass\n"
        'for ro in ("/cmd/" + n + "/data", "/cmd/" + n + "/status"):\n'
        "    try:\n"
        '        with open(ro, "w") as f:\n'
        '            f.write("x")\n'
        '        raise AssertionError("ro write should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        'print("guard-ok")\n',
        5,
        proj,
        tmp_path / "o.txt",
    )
    assert out.startswith("guard-ok\n[exit 0, "), out


def test_cmd_wait_is_bounded_by_call_timeout(tmp_path: Path) -> None:
    out = tools.run_code(
        'with open("/cmd/clone", "r+") as f:\n'
        '    f.write("exec sleep 30")\n'
        "    n = f.read().strip()\n"
        "try:\n"
        '    open("/cmd/" + n + "/wait").read()\n'
        '    raise AssertionError("wait should time out")\n'
        "except TimeoutError as e:\n"
        '    print("TIMEOUT", "read it again later" in str(e))\n',
        1,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("TIMEOUT True\n"), out


def test_cmd_persists_across_mcp_calls_and_can_be_killed(tmp_path: Path) -> None:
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
                            'with open("/cmd/clone", "r+") as f:\n'
                            '    f.write("exec sleep 30")\n'
                            "    print(f.read().strip())\n"
                        )
                    },
                },
            }
        )
        assert r1 is not None
        n = r1["result"]["content"][0]["text"].splitlines()[0]
        assert n == "0"

        r2 = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            f'assert open("/cmd/{n}/status").read().split()[2] == "Execute"\n'
                            f'with open("/cmd/{n}/ctl", "w") as f:\n'
                            '    f.write("kill")\n'
                            f'print(open("/cmd/{n}/wait").read().split(" ", 4)[4].strip())\n'
                            f'print(open("/cmd/{n}/status").read().split()[2])\n'
                        )
                    },
                },
            }
        )
        assert r2 is not None
        assert r2["result"]["content"][0]["text"].startswith("'killed'\nDone\n[exit 0, ")
    finally:
        server.close()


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
            'assert "net/" in open("/").read()\n'
            'assert "tcp/" in open("/net/").read()\n'
            # Plan 9 cs and dns lookups
            'with open("/net/cs", "r+") as f:\n'
            f'    f.write("tcp!127.0.0.1!{port}")\n'
            f'    assert "/net/tcp/clone 127.0.0.1!{port}" in f.read()\n'
            'with open("/net/dns", "r+") as f:\n'
            '    f.write("localhost a")\n'
            '    assert "localhost ip 127.0.0.1" in f.read()\n'
            # Plan 9 TCP client talking HTTP/1.1 via clone -> ctl -> data -> hangup
            'cid = open("/net/tcp/clone").read().strip()\n'
            'assert "ctl" in open(f"/net/tcp/{cid}/").read().splitlines()\n'
            'with open(f"/net/tcp/{cid}/ctl", "w") as f:\n'
            f'    f.write("connect 127.0.0.1!{port}")\n'
            'assert open(f"/net/tcp/{cid}/status").read().startswith("Established ")\n'
            f'assert open(f"/net/tcp/{{cid}}/remote").read().strip() == "127.0.0.1!{port}"\n'
            'with open(f"/net/tcp/{cid}/data", "w") as f:\n'
            '    f.write("GET /plan9 HTTP/1.1\\r\\n"'
            ' "Host: localhost\\r\\nConnection: close\\r\\n\\r\\n")\n'
            'resp = open(f"/net/tcp/{cid}/data").read()\n'
            'assert "200 OK" in resp and "hello:/plan9" in resp, resp\n'
            'with open(f"/net/tcp/{cid}/ctl", "w") as f:\n'
            '    f.write("hangup")\n'
            'assert open(f"/net/tcp/{cid}/status").read().strip().startswith("Closed")\n'
            # Plan 9 TCP announce + connect + listen + data exchange inside one script
            'with open("/net/tcp/clone", "r+") as f:\n'
            '    f.write("announce *!0")\n'
            "    lid = f.read().strip()\n"
            'listen_addr = open(f"/net/tcp/{lid}/local").read().strip()\n'
            'assert listen_addr.startswith("127.0.0.1!"), listen_addr\n'
            'with open("/net/tcp/clone", "r+") as f:\n'
            '    f.write(f"connect {listen_addr}")\n'
            "    peer_c = f.read().strip()\n"
            'peer_s = open(f"/net/tcp/{lid}/listen").read().strip()\n'
            'with open(f"/net/tcp/{peer_c}/data", "w") as f:\n'
            '    f.write("ping-tcp")\n'
            'assert open(f"/net/tcp/{peer_s}/data").read() == "ping-tcp"\n'
            'with open(f"/net/tcp/{peer_s}/data", "w") as f:\n'
            '    f.write("pong-tcp")\n'
            'assert open(f"/net/tcp/{peer_c}/data").read() == "pong-tcp"\n'
            # Plan 9 UDP announce + connect + datagram exchange
            'with open("/net/udp/clone", "r+") as f:\n'
            '    f.write("announce 127.0.0.1!0")\n'
            "    u_srv = f.read().strip()\n"
            'u_addr = open(f"/net/udp/{u_srv}/local").read().strip()\n'
            'with open("/net/udp/clone", "r+") as f:\n'
            '    f.write(f"connect {u_addr}")\n'
            "    u_cli = f.read().strip()\n"
            'with open(f"/net/udp/{u_cli}/data", "w") as f:\n'
            '    f.write("udp-dgram")\n'
            'assert open(f"/net/udp/{u_srv}/data").read() == "udp-dgram"\n'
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

    # Extensions cannot mount reserved /net/ namespace.
    rt = ExtensionRuntime()
    with pytest.raises(ExtensionError, match="reserved OAFS namespace"):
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
        'cid = open("/net/tcp/clone").read().strip()\n'
        'for ro in ("/net", "/net/tcp", f"/net/tcp/{cid}/status"):\n'
        "    try:\n"
        '        with open(ro, "w") as f:\n'
        '            f.write("x")\n'
        '        raise AssertionError("ro write should fail")\n'
        "    except PermissionError:\n"
        "        pass\n"
        "try:\n"
        '    open(f"/net/tcp/{cid}/ctl").read()\n'
        '    raise AssertionError("ctl read should fail")\n'
        "except PermissionError:\n"
        "    pass\n"
        'print("net-policy-ok")\n'
    )
    out = tools.run_code(code, 10, tmp_path, tmp_path / "o.txt")
    assert out.startswith("net-policy-ok\n[exit 0, "), out
