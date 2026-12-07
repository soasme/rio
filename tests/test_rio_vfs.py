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
        'assert "/rio/fs/" in root and "/rio/mcp/" in root and "/rio/skills/" in root\n'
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
