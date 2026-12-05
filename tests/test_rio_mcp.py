"""Rio's bash tool and the stdio MCP server that exposes it."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from rio import tools
from rio.mcp import Server, serve


def rpc(server: Server, *messages: dict[str, Any] | str) -> list[dict[str, Any]]:
    lines = [m if isinstance(m, str) else json.dumps(m) for m in messages]
    out = io.StringIO()
    serve(server, io.StringIO("\n".join(lines) + "\n"), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def request(n: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}


def test_handshake_lists_the_one_tool(tmp_path: Path) -> None:
    responses = rpc(
        Server(tmp_path, tmp_path / "out"),
        request(1, "initialize", {"protocolVersion": "2025-03-26"}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        request(2, "tools/list"),
        request(3, "ping"),
    )
    assert [r["id"] for r in responses] == [1, 2, 3]
    assert responses[0]["result"]["protocolVersion"] == "2025-03-26"
    assert responses[0]["result"]["capabilities"] == {"tools": {}}
    assert [t["name"] for t in responses[1]["result"]["tools"]] == ["bash"]
    assert responses[2]["result"] == {}


def test_call_runs_in_cwd_and_keeps_full_output(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hi")
    [response] = rpc(
        Server(tmp_path, tmp_path / "out"),
        request(1, "tools/call", {"name": "bash", "arguments": {"command": "cat a.txt"}}),
    )
    result = response["result"]
    assert not result["isError"]
    assert result["content"][0]["text"].startswith("hi\n[exit 0, ")
    assert (tmp_path / "out" / "0001.txt").read_text() == "hi"


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"name": "edit", "arguments": {}}, "unknown tool edit"),
        ({"name": "bash", "arguments": {"command": 1}}, "command must be a string"),
        ({"name": "bash", "arguments": {"command": "true", "timeout_s": 0}}, "timeout_s must"),
        ({"name": "bash", "arguments": {"command": "true", "timeout_s": True}}, "timeout_s must"),
    ],
)
def test_invalid_calls_are_tool_errors(
    tmp_path: Path, params: dict[str, Any], expected: str
) -> None:
    [response] = rpc(Server(tmp_path, tmp_path / "out"), request(1, "tools/call", params))
    assert response["result"]["isError"]
    assert expected in response["result"]["content"][0]["text"]


def test_unknown_method_and_bad_json_are_protocol_errors(tmp_path: Path) -> None:
    responses = rpc(Server(tmp_path, tmp_path / "out"), request(1, "resources/list"), "{nope")
    assert responses[0]["error"]["code"] == -32601
    assert responses[1] == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": responses[1]["error"]["message"]},
    }


def test_rio_mcp_serves_over_stdio(tmp_path: Path) -> None:
    messages = [
        request(1, "initialize", {"protocolVersion": "2025-06-18"}),
        request(2, "tools/call", {"name": "bash", "arguments": {"command": "pwd; echo err >&2"}}),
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
    assert text.startswith(f"{tmp_path}\nerr\n[exit 0, ")


def test_timeout_kills_the_process_group(tmp_path: Path) -> None:
    result = tools.bash("echo start; sleep 30 & sleep 30", 1, tmp_path, tmp_path / "o.txt")
    assert result == "start\n[killed after 1s timeout]"


def test_detached_job_does_not_block(tmp_path: Path) -> None:
    result = tools.bash("nohup sleep 30 > /dev/null 2>&1 &", 5, tmp_path, tmp_path / "o.txt")
    assert result.startswith("[exit 0, ")


def test_nonzero_exit_is_reported(tmp_path: Path) -> None:
    assert tools.bash("exit 3", 5, tmp_path, tmp_path / "o.txt").startswith("[exit 3, ")


def test_long_output_keeps_head_and_tail(tmp_path: Path) -> None:
    path = tmp_path / "o.txt"
    path.write_text("a" * 50 + "b" * 50)
    text = tools.truncate_middle(path, 20)
    assert text.startswith("a" * 10 + "\n[80 bytes omitted; full output: ")
    assert text.endswith("]\n" + "b" * 10)
