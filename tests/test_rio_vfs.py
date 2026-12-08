"""Plan-9 virtual filesystem via open('/rio/...') inside Small Python codemode."""

from __future__ import annotations

import sys
from pathlib import Path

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
            '    r1 = eval(f.read())\n'
            'with open("/rio/mcp/calc/add", "r+") as f:\n'
            '    f.write(\'{"a": 3, "b": 4}\')\n'
            '    r2 = eval(f.read())\n'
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
        'print(body.splitlines()[-1])\n',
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
        'assert full == shorthand == no_ext\n'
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
