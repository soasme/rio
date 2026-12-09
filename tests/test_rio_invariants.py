"""Architecture boundaries, Python<->Lean consistency, model invariants, and property tests."""

from __future__ import annotations

import ast
import random
import re
import time
from pathlib import Path

import pytest

from rio import acp_broker, agents, cli, inbox, mcp_client, mcp_tasks, shellenv, tools, vfs
from rio.extensions.runtime import ExtensionAPI, ExtensionRuntime
from rio.extensions.types import (
    RESERVED_VFS_NAMESPACES,
    ExtensionContext,
    FlagDefinition,
    ToolDefinition,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_RIO = REPO_ROOT / "src" / "rio"


def _module_name(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT / "src").with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _runtime_rio_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "rio" or alias.name.startswith("rio."):
                    imports.add(alias.name)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module
            and (node.module == "rio" or node.module.startswith("rio."))
        ):
            imports.add(node.module)
    return imports


def test_src_rio_import_graph_is_acyclic_and_layered() -> None:
    graph: dict[str, set[str]] = {}
    for py_file in sorted(SRC_RIO.rglob("*.py")):
        mod = _module_name(py_file)
        graph[mod] = _runtime_rio_imports(py_file) - {mod}

    # Leaf modules must never import higher-level orchestration modules.
    higher = {"rio.cli", "rio.mcp", "rio.acp", "rio.vfs"}
    leaves = {
        "rio._util",
        "rio.shellenv",
        "rio.snapshots",
        "rio.hooks",
        "rio.net",
        "rio.mcp_oauth",
        "rio.mcp_skills",
        "rio.mcp_tasks",
        "rio.version",
    }
    for leaf in leaves:
        assert not (graph.get(leaf, set()) & higher), f"{leaf} imports higher layer: {graph[leaf]}"

    # Top-level import graph across src/rio must have no cycles.
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(node: str) -> None:
        visiting.add(node)
        for dep in sorted(graph.get(node, ())):
            if dep not in graph:
                continue
            assert dep not in visiting, f"Circular top-level import detected: {node} -> {dep}"
            if dep not in visited:
                dfs(dep)
        visiting.remove(node)
        visited.add(node)

    for mod in sorted(graph):
        if mod not in visited:
            dfs(mod)


def test_python_and_lean_models_agree_on_shared_constants() -> None:
    lean_agent = (REPO_ROOT / "tests" / "lean" / "RioAgent.lean").read_text(encoding="utf-8")
    lean_cli = (REPO_ROOT / "tests" / "lean" / "RioCli.lean").read_text(encoding="utf-8")

    # Reserved VFS namespaces must match Lean's `reservedVfsNamespaces`.
    ns_match = re.search(r"def reservedVfsNamespaces : List String :=\s*\[([^\]]+)\]", lean_agent)
    assert ns_match is not None
    lean_ns = frozenset(re.findall(r'"([^"]+)"', ns_match.group(1)))
    assert lean_ns == RESERVED_VFS_NAMESPACES

    # Known agent names must match Lean's `RioCli.agents`.
    ag_match = re.search(r"def agents : List String := \[([^\]]+)\]", lean_cli)
    assert ag_match is not None
    lean_agents = set(re.findall(r'"([^"]+)"', ag_match.group(1)))
    assert lean_agents == set(agents.AGENTS) == set(agents.AGENT_SPECS)

    # Thinking levels per agent match `validate_agent_thinking` and CLI/ACP rejection.
    for agent_name, spec in agents.AGENT_SPECS.items():
        for level in agents.THINKING_LABELS:
            if level in spec.thinking_levels:
                agents.validate_agent_thinking(agent_name, level)
            else:
                with pytest.raises(ValueError):
                    agents.validate_agent_thinking(agent_name, level)


def test_dataclass_models_reject_illegal_states() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        mcp_client.McpServerConfig()
    with pytest.raises(ValueError, match="exactly one"):
        mcp_client.McpServerConfig(command="echo", url="https://example.com/mcp")
    with pytest.raises(ValueError, match="bool default"):
        FlagDefinition(name="strict", flag_type="bool", default="yes")
    with pytest.raises(ValueError, match="str default"):
        FlagDefinition(name="mode", flag_type="str", default=False)


def test_property_window_and_validators_over_randomized_inputs() -> None:
    rng = random.Random(42)

    # Tanny window() contract holds across 500 random (size, limit) pairs.
    for _ in range(500):
        size = rng.randint(0, 100_000)
        limit = rng.randint(0, 100_000)
        head, tail = tools.window(size, limit)
        assert 0 <= head <= tail <= size
        if size <= limit:
            assert (head, tail) == (size, size)
        else:
            assert head + (size - tail) <= limit

    # Adversarial fuzzing for parsers/validators: never raise unexpected errors.
    alphabet = "abc0123:/.-_ \t\r\n\x00?#@[]{}\"'\\!$"
    for _ in range(300):
        s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        if "\r" in s or "\n" in s or "\x00" in s:
            assert not mcp_client.valid_http_url(s)
            assert not mcp_client.valid_http_header("X-Test", s)
        # _split_oafs_path must reject NUL/'..' with PermissionError and return clean parts.
        try:
            parts, _ = vfs._split_oafs_path("/" + s)
        except PermissionError:
            rel = s.strip("/")
            assert "\x00" in s or any(p in ("", ".", "..") for p in rel.split("/"))
        else:
            assert "\x00" not in s
            assert all(p not in ("", ".", "..") for p in parts)
        # _sanitize_tool_event must always return None or a clean dict with valid keys.
        ev = acp_broker._sanitize_tool_event({"sessionUpdate": s, "toolCallId": s, "title": s})
        assert ev is None or ev["sessionUpdate"] in ("tool_call", "tool_call_update")

    # filter_env must always strip RIO_MCP_SOCKET_TOKEN regardless of policy.
    for drop in (True, False):
        for inherit in ("all", "core", "none"):
            out = shellenv.filter_env(
                {"RIO_MCP_SOCKET_TOKEN": "tok", "PATH": "/usr/bin"},
                shellenv.EnvPolicy(inherit=inherit, drop_secrets=drop),
            )
            assert "RIO_MCP_SOCKET_TOKEN" not in out


def test_cli_rejects_unsupported_agent_thinking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.app(["run", "-a", "codex", "-t", "max", "--cwd", str(tmp_path), "hello"])
    assert exc.value.code == 1
    assert "thought_level" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc2:
        cli.app(["run", "-a", "gemini", "-t", "high", "--cwd", str(tmp_path), "hello"])
    assert exc2.value.code == 1
    assert "thought_level" in capsys.readouterr().err


def test_task_manager_ttl_expiry_and_extension_context_helpers(tmp_path: Path) -> None:
    # TaskManager expires completed tasks once ttl_ms elapses.
    tm = mcp_tasks.TaskManager()
    try:
        created = tm.create(lambda _cancel: {"ok": True}, ttl_ms=20)
        tid = created["taskId"]
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            cur = tm.get(tid)
            if cur is not None and cur["status"] == "completed":
                break
            time.sleep(0.01)
        time.sleep(0.04)
        assert tm.get(tid) is None
    finally:
        tm.close()

    # Untested ExtensionContext + ExtensionAPI surface: steer, snapshots, get_tools, unregister_mcp.
    work = tmp_path / "repo"
    work.mkdir()
    (work / "a.txt").write_text("v1", encoding="utf-8")
    ib = inbox.EventInbox(tmp_path / "run", work)
    rt = ExtensionRuntime()

    def setup_ext(rio: ExtensionAPI) -> None:
        rio.register_tool(ToolDefinition(name="t1", description="demo", execute=lambda a, c: "ok"))
        assert [t.name for t in rio.get_tools()] == ["t1"]
        rio.register_mcp_server("srv", mcp_client.McpServerConfig(command="echo"))
        assert "srv" in rt.mcp_servers()
        rio.unregister_mcp_server("srv")
        assert "srv" not in rt.mcp_servers()

    rt.load_setup("demo", setup_ext)
    ctx = ExtensionContext(
        cwd=work,
        run_dir=tmp_path / "run",
        run_id="run",
        mode="mcp",
        runtime=rt,
        inbox=ib,
        snapshots_root=tmp_path / "snaps",
    )
    try:
        assert ctx.steer("focus on tests", sender="ext") is True
        drained = ib.drain_undelivered()
        assert len(drained) == 1 and drained[0].body == "focus on tests"

        snap = ctx.create_snapshot(label="cp")
        (work / "a.txt").write_text("v2", encoding="utf-8")
        res = ctx.restore_snapshot(snap.snapshot_id, force=True)
        assert res.restored == ["a.txt"]
        assert (work / "a.txt").read_text(encoding="utf-8") == "v1"
    finally:
        ib.close()


def test_runtime_has_no_pydantic_or_temporal_typing_dependency() -> None:
    """Every ``rio.*`` module must import cleanly when pydantic and temporal_typing are absent."""
    import subprocess
    import sys

    probe = (
        "import importlib, pkgutil, sys\n"
        "sys.modules['pydantic'] = None\n"
        "sys.modules['temporal_typing'] = None\n"
        "import rio\n"
        "for mod in pkgutil.walk_packages(rio.__path__, prefix='rio.'):\n"
        "    if mod.name.endswith('.__main__'):\n"
        "        continue\n"
        "    importlib.import_module(mod.name)\n"
        "import evals.sandbox, evals.run\n"
        "import rio.tools as t\n"
        "assert t.timeout_ok(1) and not t.timeout_ok(0)\n"
        "assert t.window(10, 4) == (2, 8)\n"
        "print('RUNTIME_CLEAN')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "RUNTIME_CLEAN" in proc.stdout
