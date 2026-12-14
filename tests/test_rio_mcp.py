"""Rio's Small Python codemode tool and the stdio MCP server that exposes it."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from rio import mcp, tools
from rio.mcp import Server, serve


def rpc(server: Server, *messages: dict[str, Any] | str) -> list[dict[str, Any]]:
    lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
    out = io.StringIO()
    serve(server, io.StringIO("\n".join(lines) + "\n"), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def request(n: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}


def test_handshake_lists_the_one_python_tool(tmp_path: Path) -> None:
    responses = rpc(
        Server(tmp_path, tmp_path / "out"),
        request(1, "initialize", {"protocolVersion": "2025-03-26"}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        request(2, "tools/list"),
        request(3, "ping"),
    )
    assert [r["id"] for r in responses] == [1, 2, 3]
    assert responses[0]["result"]["protocolVersion"] == "2025-03-26"
    assert responses[0]["result"]["capabilities"] == {
        "tools": {},
        "resources": {},
        "extensions": {
            "io.modelcontextprotocol/skills": {"directoryRead": True},
        },
    }
    assert [t["name"] for t in responses[1]["result"]["tools"]] == ["python"]
    assert responses[2]["result"] == {}


def test_call_runs_in_cwd_and_keeps_full_output(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hi")
    [response] = rpc(
        Server(tmp_path, tmp_path / "out"),
        request(
            1,
            "tools/call",
            {"name": "python", "arguments": {"code": 'print(open("a.txt").read())'}},
        ),
    )
    result = response["result"]
    assert not result["isError"]
    assert result["content"][0]["text"].startswith("hi\n[exit 0, ")
    assert (tmp_path / "out" / "0001.txt").read_text() == "hi\n"


def test_stdlib_imports_are_blocked_with_hint(tmp_path: Path) -> None:
    text = tools.run_code("import json", 5, tmp_path, tmp_path / "o.txt")
    assert "ModuleNotFoundError" in text
    assert tools.IMPORT_HINT in text
    assert "$RIO_SCRATCH" in text
    assert "[exit 1, " in text


def test_name_error_reminds_about_fresh_interpreter(tmp_path: Path) -> None:
    text = tools.run_code("print(from_previous_call)", 5, tmp_path, tmp_path / "o.txt")
    assert "NameError" in text
    assert tools.NAME_ERROR_HINT in text
    assert "[exit 1, " in text


def test_python_tool_description_guides_orchestration_and_scratchpad() -> None:
    desc = str(tools.PYTHON["description"])
    assert "fresh interpreter" in desc
    assert "do not persist" in desc
    assert "/mnt/scratch/" in desc
    assert "$RIO_SCRATCH" in desc


def test_mcp_server_runs_scratch_script_via_cmd_with_python3(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    run_dir = tmp_path / "run"
    [write_resp, run_resp] = rpc(
        Server(ws, run_dir / "out"),
        request(
            1,
            "tools/call",
            {
                "name": "python",
                "arguments": {
                    "code": (
                        'open("/mnt/scratch/parse.py", "w").write('
                        "\"import json\\nprint(json.dumps({'ok': 42}))\\n\")"
                    )
                },
            },
        ),
        request(
            2,
            "tools/call",
            {
                "name": "python",
                "arguments": {
                    "code": (
                        'f = open("/cmd/clone", "r+")\n'
                        "f.write('exec python3 \"$RIO_SCRATCH/parse.py\"')\n"
                        "n = f.read().strip()\n"
                        'open(f"/cmd/{n}/wait").read()\n'
                        'print(open(f"/cmd/{n}/data").read().strip())\n'
                    )
                },
            },
        ),
    )
    assert not write_resp["result"]["isError"]
    assert not run_resp["result"]["isError"]
    assert run_resp["result"]["content"][0]["text"].startswith('{"ok": 42}\n[exit 0, ')
    assert (run_dir / "scratch" / "parse.py").is_file()
    assert list(ws.iterdir()) == []


def test_per_call_tmp_is_writable_and_ephemeral(tmp_path: Path) -> None:
    first = tools.run_code(
        'open("/tmp/note.txt", "w").write("hello")\nprint(open("/tmp/note.txt").read())',
        5,
        tmp_path,
        tmp_path / "o1.txt",
    )
    assert first.startswith("hello\n[exit 0, ")
    second = tools.run_code(
        'open("/tmp/note.txt").read()',
        5,
        tmp_path,
        tmp_path / "o2.txt",
    )
    assert "FileNotFoundError" in second
    assert "[exit 1, " in second


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"name": "bash", "arguments": {"command": "true"}}, "unknown tool bash"),
        ({"name": "edit", "arguments": {}}, "unknown tool edit"),
        ({"name": "python", "arguments": {"code": 1}}, "code must be a string"),
        ({"name": "python", "arguments": {"code": "pass", "timeout_s": 0}}, "timeout_s must"),
        ({"name": "python", "arguments": {"code": "pass", "timeout_s": True}}, "timeout_s must"),
    ],
)
def test_invalid_calls_are_tool_errors(
    tmp_path: Path, params: dict[str, Any], expected: str
) -> None:
    [response] = rpc(Server(tmp_path, tmp_path / "out"), request(1, "tools/call", params))
    assert response["result"]["isError"]
    assert expected in response["result"]["content"][0]["text"]


def test_unknown_method_and_bad_json_are_protocol_errors(tmp_path: Path) -> None:
    responses = rpc(Server(tmp_path, tmp_path / "out"), request(1, "prompts/list"), "{nope")
    assert responses[0]["error"]["code"] == -32601
    assert responses[1] == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": responses[1]["error"]["message"]},
    }


def test_rio_mcp_serves_over_stdio(tmp_path: Path) -> None:
    (tmp_path / "msg.txt").write_text("from-file")
    messages = [
        request(1, "initialize", {"protocolVersion": "2025-06-18"}),
        request(
            2,
            "tools/call",
            {
                "name": "python",
                "arguments": {"code": 'print(open("msg.txt").read()); print(1 + 2)'},
            },
        ),
    ]
    result = subprocess.run(
        [sys.executable, "-m", "rio", "mcp", "--cwd", str(tmp_path), "--out", str(tmp_path / "o")],
        input="".join(json.dumps(m) + "\n" for m in messages),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    text = responses[1]["result"]["content"][0]["text"]
    assert text.startswith("from-file\n3\n[exit 0, ")


def test_timeout_stops_infinite_loop(tmp_path: Path) -> None:
    result = tools.run_code(
        "print('start')\nwhile True:\n    pass", 1, tmp_path, tmp_path / "o.txt"
    )
    assert result == "start\n[killed after 1s timeout]"


def test_system_exit_codes_are_reported(tmp_path: Path) -> None:
    assert tools.run_code("exit(3)", 5, tmp_path, tmp_path / "o1.txt").startswith("[exit 3, ")
    assert tools.run_code("exit(0)", 5, tmp_path, tmp_path / "o2.txt").startswith("[exit 0, ")
    msg = tools.run_code('raise SystemExit("boom")', 5, tmp_path, tmp_path / "o3.txt")
    assert msg.startswith("boom\n[exit 1, ")


def test_long_output_keeps_head_and_tail(tmp_path: Path) -> None:
    path = tmp_path / "o.txt"
    path.write_text("a" * 50 + "b" * 50)
    text = tools.truncate_middle(path, 20)
    assert text.startswith("a" * 10 + "\n[80 bytes omitted; full output: ")
    assert text.endswith("]\n" + "b" * 10)


def test_oversized_line_yields_one_error_and_serving_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp, "MAX_MCP_LINE_BYTES", 64)
    ping = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
    reader = io.StringIO("x" * 200 + "\n" + ping + "\n")
    writer = io.StringIO()
    mcp.serve(mcp.Server(tmp_path, tmp_path / "out", servers={}), reader, writer)
    replies = [json.loads(line) for line in writer.getvalue().splitlines()]
    assert [r.get("id") for r in replies] == [None, 2]
    assert replies[0]["error"]["code"] == -32600
