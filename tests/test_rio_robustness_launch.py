"""Slow ACP clients, launch-file staging, signal cleanup, MCP HTTP sessions, and hook timing."""

from __future__ import annotations

import argparse
import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from rio import mcp
from rio._util import stage_launch_files
from rio.acp import _StdioWire
from rio.agents import _user_bin_dirs
from rio.cli import _add_extension_flags
from rio.cmd import CmdManager
from rio.extensions import ExtensionRuntime
from rio.extensions.types import ExtensionContext, FlagDefinition
from rio.hooks import HookConfig, install_hooks
from rio.mcp_client import McpClient, McpServerConfig


def test_acp_wire_waits_for_slow_client_instead_of_stopping() -> None:
    read_fd, write_fd = os.pipe()
    wire = _StdioWire(write_fd)
    sent = threading.Thread(
        target=lambda: [wire.send({"n": i, "pad": "x" * 512}) for i in range(3000)]
    )
    sent.start()
    time.sleep(6)  # the client reads nothing for longer than the old 5 s deadline
    assert not wire.stopped.is_set()
    buf = b""
    with os.fdopen(read_fd, "rb") as reader:
        while buf.count(b"\n") < 3000:
            buf += reader.read1(1 << 16)
        sent.join(timeout=10)
        wire.done.set()
    numbers = [json.loads(line)["n"] for line in buf.splitlines()]
    assert numbers == list(range(3000))
    os.close(write_fd)


def test_staging_restores_mode_and_keeps_existing_empty_dir(tmp_path: Path) -> None:
    kept = tmp_path / ".agents"
    kept.mkdir()
    created = tmp_path / ".gemini" / "settings.json"
    committed = tmp_path / "mcp.json"
    committed.write_text("original")
    committed.chmod(0o644)
    with stage_launch_files(
        {kept / "mcp_config.json": "{}", created: "{}", committed: "{}"}, cwd=tmp_path
    ):
        assert committed.read_text() == "{}"
    assert committed.read_text() == "original"
    assert committed.stat().st_mode & 0o777 == 0o644
    assert kept.is_dir()
    assert not created.parent.exists()


def test_concurrent_staging_of_the_same_file_fails(tmp_path: Path) -> None:
    target = tmp_path / ".agents" / "mcp_config.json"
    with stage_launch_files({target: "run-a"}, cwd=tmp_path):
        with (
            pytest.raises(OSError, match="Another rio run"),
            stage_launch_files({target: "run-b"}, cwd=tmp_path),
        ):
            pass
        assert target.read_text() == "run-a"
    assert not target.exists()


LAUNCH_SCRIPT = """
import sys
from pathlib import Path
from rio.agents import Launch
from rio.cli import launch
cwd = Path(sys.argv[1])
spec = Launch(argv=[sys.executable, "-c", "import time; time.sleep(60)"],
              files={cwd / "staged.json": "rio"})
launch(spec, cwd)
"""


def test_rio_run_sigterm_restores_launch_files(tmp_path: Path) -> None:
    staged = tmp_path / "staged.json"
    staged.write_text("user")
    proc = subprocess.Popen([sys.executable, "-c", LAUNCH_SCRIPT, str(tmp_path)])
    deadline = time.monotonic() + 10
    while staged.read_text() != "rio" and time.monotonic() < deadline:
        time.sleep(0.05)
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=15)
    assert staged.read_text() == "user"


def test_nvm_picks_newest_node_numerically(tmp_path: Path) -> None:
    for version in ("v9.11.2", "v20.11.0", "v20.9.0", "v22.1.0"):
        (tmp_path / ".nvm" / "versions" / "node" / version / "bin").mkdir(parents=True)
    nvm = [d for d in _user_bin_dirs(tmp_path) if ".nvm" in str(d)]
    assert nvm == [tmp_path / ".nvm" / "versions" / "node" / "v22.1.0" / "bin"]


def test_extension_flag_colliding_with_rio_option_is_a_clear_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model")
    with pytest.raises(SystemExit):
        _add_extension_flags(parser, [FlagDefinition(name="model", extension="demo")])
    assert "flag --model conflicts with rio" in capsys.readouterr().err


def test_initialize_negotiates_supported_version(tmp_path: Path) -> None:
    server = mcp.Server(tmp_path, tmp_path / "out", servers={})
    try:
        for asked, answered in (("1999-01-01", "2025-06-18"), ("2025-03-26", "2025-03-26")):
            reply = server.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": asked},
                }
            )
            assert reply is not None
            assert reply["result"]["protocolVersion"] == answered
    finally:
        server.close()


def test_slow_post_cmd_hook_does_not_delay_wait(tmp_path: Path) -> None:
    runtime = ExtensionRuntime()
    install_hooks(runtime, HookConfig(post_cmd=["sleep 5"]), tmp_path)
    ctx = ExtensionContext(cwd=tmp_path, run_dir=tmp_path, run_id="t", mode="mcp", runtime=runtime)
    cmds = CmdManager(tmp_path, tmp_path / "out", extensions=runtime, ext_ctx=ctx)
    try:
        job = cmds.submit("true", 10)
        started = time.monotonic()
        cmds.wait(job.removeprefix("/cmd/"))
        assert time.monotonic() - started < 3
    finally:
        cmds.close()


def test_http_session_restart_version_header_and_multiline_sse() -> None:
    state: dict[str, Any] = {"sessions": 0, "expire_next": False, "missing_header": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = msg.get("method")
            sid = self.headers.get("Mcp-Session-Id")
            if method != "initialize":
                if self.headers.get("MCP-Protocol-Version") != "2025-06-18":
                    state["missing_header"] += 1
                if state["expire_next"] or sid != f"s{state['sessions']}":
                    state["expire_next"] = False
                    self.send_response(404)
                    self.end_headers()
                    return
            if "id" not in msg:
                self.send_response(202)
                self.end_headers()
                return
            headers: dict[str, str] = {}
            if method == "initialize":
                state["sessions"] += 1
                headers["Mcp-Session-Id"] = f"s{state['sessions']}"
                result: dict[str, Any] = {"protocolVersion": "2025-06-18", "capabilities": {}}
            else:
                result = {"content": [{"type": "text", "text": "ok"}], "isError": False}
            reply = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}, indent=1)
            event = "".join(f"data: {line}\n" for line in reply.splitlines()) + "\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(event.encode())

        def log_message(self, format: str, *args: Any) -> None:
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    client = McpClient(
        {"s": McpServerConfig(url=f"http://127.0.0.1:{httpd.server_address[1]}/mcp")}
    )
    try:
        assert client.call("s.x") == "ok"
        state["expire_next"] = True
        assert client.call("s.x") == "ok"
        assert state["sessions"] == 2
        assert state["missing_header"] == 0
    finally:
        client.close()
        httpd.shutdown()
