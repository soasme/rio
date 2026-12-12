"""User-only lifecycle hooks (rio.hooks) and git-safe workspace snapshots (rio.snapshots)."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from rio import acp, mcp, snapshots
from rio.agents import Launch, Run
from rio.cli import app
from rio.cmd import CmdManager
from rio.extensions import ExtensionRuntime
from rio.extensions.types import ExtensionBlockedError, ExtensionContext
from rio.hooks import HookConfig, install_hooks, load_hooks
from rio.mcp_client import McpClient, McpServerConfig
from rio.snapshots import (
    MAX_SNAPSHOT_FILE_BYTES,
    SnapshotConflictError,
    SnapshotError,
    SnapshotStore,
    load_snapshots_enabled,
)


def _hooked(tmp_path: Path, config: HookConfig) -> dict[str, Any]:
    """Shell hooks installed as the ``shell_hooks`` extension, as ``rio mcp`` does."""
    runtime = ExtensionRuntime()
    install_hooks(runtime, config, tmp_path)
    ctx = ExtensionContext(
        cwd=tmp_path, run_dir=tmp_path, run_id="test", mode="mcp", runtime=runtime
    )
    return {"extensions": runtime, "ext_ctx": ctx}


def test_load_hooks_reads_user_config_only_and_normalizes(tmp_path: Path) -> None:
    home = tmp_path / "rio-home"
    home.mkdir()
    (home / "config.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "timeout_s": 15,
                    "pre_cmd": "echo ok",
                    "post_cmd": ["echo a", "  ", "echo b"],
                    "pre_mcp": ["true"],
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = load_hooks(home)
    assert cfg.timeout_s == 15
    assert cfg.pre_cmd == ["echo ok"]
    assert cfg.post_cmd == ["echo a", "echo b"]
    assert cfg.pre_mcp == ["true"]
    assert cfg.post_mcp == []

    # Missing or malformed config falls back cleanly to empty HookConfig.
    empty_home = tmp_path / "empty"
    assert load_hooks(empty_home) == HookConfig()


def test_pre_cmd_hook_blocks_before_spawn_and_surfaces_stderr_in_small_python(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "should_not_exist"
    hooks = HookConfig(pre_cmd=["echo 'rm is forbidden' >&2; exit 2"])
    server = mcp.Server(tmp_path, tmp_path / "out", hooks=hooks)
    try:
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            'with open("/cmd/clone", "r+") as f:\n'
                            f'    f.write("exec touch {marker}")\n'
                            "    print(f.read())\n"
                        )
                    },
                },
            }
        )
        assert reply is not None
        text = reply["result"]["content"][0]["text"]
        assert "Extension before_cmd blocked: pre_cmd hook: rm is forbidden" in text
        assert not marker.exists()
        assert server.cmd_manager.info("0").state == "Open"
        assert server.cmd_manager.info("0").pid == 0
    finally:
        server.close()


def test_pre_cmd_and_post_cmd_hooks_receive_json_payload(tmp_path: Path) -> None:
    log = tmp_path / "hooks.jsonl"
    record_script = (
        f"{sys.executable} -c "
        f'"import json, sys; d = json.load(sys.stdin); '
        f"open({str(log)!r}, 'a').write(json.dumps(d) + '\\n')\""
    )
    hooks = HookConfig(
        pre_cmd=[record_script],
        # Post hook failing must not break the job.
        post_cmd=[record_script, "exit 7"],
    )
    mgr = CmdManager(tmp_path, tmp_path / "out", **_hooked(tmp_path, hooks))
    try:
        n = mgr.clone()
        mgr.ctl(n, "exec echo hook-ran")
        assert mgr.wait(n).endswith(" ''\n")
        assert mgr.data(n) == "hook-ran\n"
    finally:
        mgr.close()

    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in entries] == ["pre_cmd", "post_cmd"]
    assert entries[0]["command"] == "echo hook-ran"
    assert entries[1]["status"] == "exited"
    assert entries[1]["returncode"] == 0


def test_pre_cmd_hook_timeout_blocks_execution(tmp_path: Path) -> None:
    hooks = HookConfig(timeout_s=1, pre_cmd=["sleep 10"])
    mgr = CmdManager(tmp_path, tmp_path / "out", **_hooked(tmp_path, hooks))
    try:
        with pytest.raises(ExtensionBlockedError, match="timed out"):
            mgr.ctl(mgr.clone(), "exec echo never")
    finally:
        mgr.close()


def test_pre_mcp_hook_blocks_before_connect_and_post_mcp_observes(tmp_path: Path) -> None:
    # Blocking pre_mcp stops the call BEFORE connecting to a nonexistent server binary.
    blocking = HookConfig(pre_mcp=["echo 'tool denied' >&2; exit 1"])
    client = McpClient(
        {"demo": McpServerConfig(command="/nonexistent-binary-should-not-start")},
        **_hooked(tmp_path, blocking),
    )
    with pytest.raises(ExtensionBlockedError, match="pre_mcp hook: tool denied"):
        client.call("demo.echo", {"x": 1})
    assert client.connections == {}

    # Allowing pre_mcp + observing post_mcp against a real stdio MCP server.
    fake_server = tmp_path / "mcp_echo.py"
    fake_server.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if 'id' not in msg:\n"
        "        continue\n"
        "    m = msg['method']\n"
        "    if m == 'initialize':\n"
        "        res = {'protocolVersion': '2025-06-18', 'capabilities': {}}\n"
        "    elif m == 'tools/call':\n"
        "        res = {'content': [{'type': 'text', 'text': 'pong'}]}\n"
        "    else:\n"
        "        res = {}\n"
        "    reply = {'jsonrpc': '2.0', 'id': msg['id'], 'result': res}\n"
        "    sys.stdout.write(json.dumps(reply) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    log = tmp_path / "mcp_hooks.jsonl"
    record_script = (
        f"{sys.executable} -c "
        f'"import json, sys; d = json.load(sys.stdin); '
        f"open({str(log)!r}, 'a').write(json.dumps(d) + '\\n')\""
    )
    observing = HookConfig(pre_mcp=[record_script], post_mcp=[record_script])
    live = McpClient(
        {"demo": McpServerConfig(command=sys.executable, args=[str(fake_server)])},
        **_hooked(tmp_path, observing),
    )
    try:
        assert live.call("demo.ping", {"msg": "hi"}) == "pong"
    finally:
        live.close()

    entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in entries] == ["pre_mcp", "post_mcp"]
    assert entries[0]["server"] == "demo"
    assert entries[0]["tool"] == "ping"
    assert entries[0]["arguments"] == {"msg": "hi"}
    assert entries[1]["is_error"] is False

    # Same hooks routed through mcp.Server's unified ExtensionRuntime pipeline.
    log.unlink()
    server = mcp.Server(
        tmp_path,
        tmp_path / "out",
        servers={"demo": McpServerConfig(command=sys.executable, args=[str(fake_server)])},
        hooks=observing,
    )
    try:
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "python",
                    "arguments": {
                        "code": (
                            'with open("/mnt/mcp/demo/ping", "r+") as f:\n'
                            '    f.write(\'{"msg": "via-server"}\')\n'
                            "    print(f.read())\n"
                        )
                    },
                },
            }
        )
        assert reply is not None
        assert "pong" in reply["result"]["content"][0]["text"]
    finally:
        server.close()

    server_entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [e["event"] for e in server_entries] == ["pre_mcp", "post_mcp"]
    assert server_entries[0]["arguments"] == {"msg": "via-server"}
    assert server_entries[1]["is_error"] is False


def test_snapshot_create_restore_ignores_large_and_ignored_files(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("v1\n", encoding="utf-8")
    script = work / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o755)
    (work / "sub").mkdir()
    (work / "sub" / "b.txt").write_text("keep\n", encoding="utf-8")

    # Git-ignored dir and >1 MiB file must be excluded from snapshot and untouched on restore.
    (work / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    venv_file = work / ".venv" / "marker.txt"
    venv_file.parent.mkdir()
    venv_file.write_text("venv-state", encoding="utf-8")
    big_file = work / "big.bin"
    big_file.write_bytes(b"x" * (MAX_SNAPSHOT_FILE_BYTES + 10))

    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create(label="before")
    assert not (work / ".git").exists()

    # Simulate agent edits: modify a.txt, delete sub/b.txt, add extra.txt.
    (work / "a.txt").write_text("v2\n", encoding="utf-8")
    (work / "sub" / "b.txt").unlink()
    (work / "extra.txt").write_text("generated\n", encoding="utf-8")
    store.finalize(rec.snapshot_id)

    res = store.restore(rec.snapshot_id)
    assert (work / "a.txt").read_text(encoding="utf-8") == "v1\n"
    assert (work / "sub" / "b.txt").read_text(encoding="utf-8") == "keep\n"
    assert not (work / "extra.txt").exists()
    assert (script.stat().st_mode & 0o111) != 0
    assert venv_file.read_text(encoding="utf-8") == "venv-state"
    assert big_file.stat().st_size == MAX_SNAPSHOT_FILE_BYTES + 10
    assert set(res.restored) == {"a.txt", "sub/b.txt"}
    assert res.removed == ["extra.txt"]


def test_concurrent_snapshot_stores_lose_no_records(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("a\n", encoding="utf-8")
    root = tmp_path / "snaps"
    SnapshotStore(work, root=root).create(label="init")
    barrier = threading.Barrier(8)
    ids: list[str] = []

    def worker() -> None:
        store = SnapshotStore(work, root=root)
        barrier.wait()
        for _ in range(3):
            rec = store.create(label="t")
            store.finalize(rec.snapshot_id)
            ids.append(rec.snapshot_id)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    records = SnapshotStore(work, root=root).list()
    assert len(ids) == 24
    assert set(ids) <= {r.snapshot_id for r in records}
    assert all(r.post_tree is not None for r in records if r.snapshot_id in ids)


def test_snapshot_follows_workspace_gitignore(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "build").mkdir(parents=True)
    (work / "logs").mkdir()
    (work / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (work / "logs" / ".gitignore").write_text("secret.txt\n", encoding="utf-8")
    (work / "build" / "gen.py").write_text("v1\n", encoding="utf-8")
    (work / "debug.log").write_text("log1\n", encoding="utf-8")
    (work / "logs" / "secret.txt").write_text("s1\n", encoding="utf-8")

    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create()
    (work / "build" / "gen.py").write_text("v2\n", encoding="utf-8")
    (work / "debug.log").write_text("log2\n", encoding="utf-8")
    (work / "logs" / "secret.txt").write_text("s2\n", encoding="utf-8")
    store.finalize(rec.snapshot_id)

    res = store.restore(rec.snapshot_id)
    assert res.restored == ["build/gen.py"]
    assert (work / "build" / "gen.py").read_text(encoding="utf-8") == "v1\n"
    assert (work / "debug.log").read_text(encoding="utf-8") == "log2\n"
    assert (work / "logs" / "secret.txt").read_text(encoding="utf-8") == "s2\n"


def test_snapshot_skips_dependency_dirs_without_gitignore(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "node_modules").mkdir(parents=True)
    (work / ".venv").mkdir()
    (work / "node_modules" / "x.js").write_text("x\n", encoding="utf-8")
    (work / ".venv" / "y").write_text("y\n", encoding="utf-8")
    (work / "app.py").write_text("a\n", encoding="utf-8")
    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create()
    assert sorted(store._ls_tree(rec.tree)) == ["app.py"]


def test_snapshot_prune_keeps_newest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(snapshots, "MAX_SNAPSHOTS", 3)
    work = tmp_path / "work"
    work.mkdir()
    store = SnapshotStore(work, root=tmp_path / "snaps")
    ids: list[str] = []
    for i in range(5):
        (work / "f.txt").write_text(f"{i}\n", encoding="utf-8")
        ids.append(store.create(label=str(i)).snapshot_id)
    assert [r.snapshot_id for r in store.list()] == ids[-3:]
    assert store.get(ids[0]) is None


def test_snapshot_restore_detects_post_run_conflicts_and_allows_force(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "app.py").write_text("x = 1\n", encoding="utf-8")
    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create(label="run")

    # Agent edits app.py, then run finalizes snapshot.
    (work / "app.py").write_text("x = 2\n", encoding="utf-8")
    store.finalize(rec.snapshot_id)

    # User edits app.py AFTER the run finished -> conflict!
    (work / "app.py").write_text("x = 3\n", encoding="utf-8")
    with pytest.raises(SnapshotConflictError) as exc_info:
        store.restore(rec.snapshot_id)
    assert exc_info.value.conflicts == ["app.py"]
    assert (work / "app.py").read_text(encoding="utf-8") == "x = 3\n"

    # --force overrides the conflict.
    res = store.restore(rec.snapshot_id, force=True)
    assert res.restored == ["app.py"]
    assert (work / "app.py").read_text(encoding="utf-8") == "x = 1\n"


def test_snapshot_ignores_malicious_repo_git_config_fsmonitor_and_hooks(tmp_path: Path) -> None:
    work = tmp_path / "untrusted"
    work.mkdir()
    pwned = tmp_path / "pwned"
    git_dir = work / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text(
        f"[core]\n\tfsmonitor = touch {pwned}\n\thooksPath = {work / '.git' / 'hooks'}\n",
        encoding="utf-8",
    )
    (work / "README.md").write_text("hello\n", encoding="utf-8")

    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create(label="safe")
    (work / "README.md").write_text("changed\n", encoding="utf-8")
    store.finalize(rec.snapshot_id)
    store.restore(rec.snapshot_id)

    assert not pwned.exists()
    assert (work / "README.md").read_text(encoding="utf-8") == "hello\n"


def test_snapshot_cli_create_list_restore_and_acp_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    work = tmp_path / "proj"
    work.mkdir()
    (work / "note.txt").write_text("before\n", encoding="utf-8")

    app(["snapshot", "create", "--cwd", str(work), "--label", "manual"])
    snap_id = capsys.readouterr().out.strip()
    assert snap_id

    app(["snapshot", "list", "--cwd", str(work)])
    listed = capsys.readouterr().out
    assert snap_id in listed
    assert "manual" in listed

    (work / "note.txt").write_text("after\n", encoding="utf-8")
    app(["snapshot", "diff", snap_id, "--cwd", str(work)])
    assert "-before\n+after\n" in capsys.readouterr().out
    app(["snapshot", "restore", snap_id, "--cwd", str(work)])
    restored_msg = capsys.readouterr().out
    assert snap_id in restored_msg
    assert (work / "note.txt").read_text(encoding="utf-8") == "before\n"

    # Config toggle + ACP automatic per-turn snapshot.
    rio_home = home / ".config" / "rio"
    rio_home.mkdir(parents=True, exist_ok=True)
    assert not load_snapshots_enabled(rio_home)
    (rio_home / "config.json").write_text(json.dumps({"snapshots": True}), encoding="utf-8")
    assert load_snapshots_enabled(rio_home)

    done = threading.Event()

    def editing_runner(
        run: Run,
        spec: Launch,
        on_chunk: Callable[[str], None],
        handle: acp._ProcessHandle,
    ) -> acp.PromptResult:
        (run.cwd / "note.txt").write_text("acp-edited\n", encoding="utf-8")
        return acp.PromptResult(returncode=0)

    out: list[dict[str, Any]] = []

    def write(msg: dict[str, Any]) -> None:
        out.append(msg)
        if msg.get("id") == 3:
            done.set()

    server = acp.Server(
        write,
        runs_root=tmp_path / "runs",
        rio_home=rio_home,
        runner=editing_runner,
    )
    server.receive(
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}}
        ).encode()
    )
    server.receive(
        json.dumps(
            {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(work)}}
        ).encode()
    )
    sid = out[-1]["result"]["sessionId"]
    server.receive(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "edit"}]},
            }
        ).encode()
    )
    assert done.wait(timeout=5)
    server.close()

    store = SnapshotStore(work, root=home / ".local" / "state" / "rio" / "snapshots")
    snaps = store.list()
    assert len(snaps) == 2
    assert snaps[-1].post_tree is not None
    assert (work / "note.txt").read_text(encoding="utf-8") == "acp-edited\n"
    store.restore(snaps[-1].snapshot_id)
    assert (work / "note.txt").read_text(encoding="utf-8") == "before\n"


def test_snapshot_restores_bytes_exactly_despite_gitattributes(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / ".gitattributes").write_text("* text=auto\n")
    (work / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create(label="crlf")
    (work / "a.txt").write_bytes(b"changed\n")
    store.finalize(rec.snapshot_id)
    store.restore(rec.snapshot_id)
    assert (work / "a.txt").read_bytes() == b"one\r\ntwo\r\n"


def test_snapshot_diff_names_each_change_and_follows_finalize(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "app.py").write_text("x = 1\n")
    (work / "old.txt").write_text("gone\n")
    (work / "logo.bin").write_bytes(b"\x00\x01")
    store = SnapshotStore(work, root=tmp_path / "snaps")
    rec = store.create(label="run")
    assert store.diff(rec.snapshot_id) == ""

    (work / "app.py").write_text("x = 2\n")
    (work / "old.txt").unlink()
    (work / "new.txt").write_text("hi\n")
    (work / "logo.bin").write_bytes(b"\x00\x02")
    diff = store.diff(rec.snapshot_id)  # not finalized: to the workspace now
    assert "-x = 1\n+x = 2\n" in diff
    assert "deleted file mode" in diff and "+++ b/new.txt" in diff
    assert "Binary files a/logo.bin and b/logo.bin differ" in diff

    store.finalize(rec.snapshot_id)
    (work / "app.py").write_text("x = 3\n")  # after the run: not the run's change
    assert store.diff(rec.snapshot_id) == diff
    with pytest.raises(SnapshotError):
        store.diff("missing")
