"""Agent CLIs launch headless with Rio's lean prompt and Small Python codemode over MCP."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from rio import agents
from rio.agents import AGENTS, GEMINI_BUILTINS, Launch, Run, fallback_path, resolve_launch
from rio.cli import _resolve_task, app, launch
from rio.tools import MAX_TIMEOUT_S


def run(
    tmp_path: Path,
    model: str | None = None,
    mcp_socket: Path | None = None,
    mcp_socket_token: str | None = None,
    mcp_servers: list[str] | None = None,
) -> Run:
    return Run(
        task="fix it",
        cwd=tmp_path / "project",
        home=tmp_path / "run",
        model=model,
        mcp_socket=mcp_socket,
        mcp_socket_token=mcp_socket_token,
        mcp_servers=mcp_servers or [],
        inbox_key="k3y",
    )


def test_server_runs_rio_mcp_for_the_run(tmp_path: Path) -> None:
    server = run(tmp_path).server
    args = server["args"]
    assert isinstance(args, list)
    assert args[-5:] == [
        "mcp",
        "--cwd",
        str(tmp_path / "project"),
        "--out",
        str(tmp_path / "run/out"),
    ]
    assert str(server["command"]).startswith(str(Path(sys.executable).parent))


def test_server_forwards_session_mcp_socket(tmp_path: Path) -> None:
    sock = tmp_path / "s.sock"
    r = run(tmp_path, mcp_socket=sock, mcp_socket_token="tok")
    args = r.server["args"]
    assert isinstance(args, list)
    assert args[-2:] == ["--mcp-socket", str(sock)]
    assert r.server_env == {"RIO_MCP_SOCKET_TOKEN": "tok", "RIO_INBOX_KEY": "k3y"}


def test_prompt_is_lean_and_defers_to_python_tool(tmp_path: Path) -> None:
    system = run(tmp_path).system
    assert str(tmp_path / "project") in system
    assert "Your tool is python" in system
    assert "do not persist" in system
    assert "/mnt/scratch/" in system
    assert "reply without calling a tool" in system
    assert "MCP servers" not in system


def test_prompt_lists_configured_mcp_servers(tmp_path: Path) -> None:
    system = run(tmp_path, mcp_servers=["docs", "fs"]).system
    assert "MCP servers: /mnt/mcp/{docs,fs}/." in system


def test_claude_uses_only_rio_python(tmp_path: Path) -> None:
    spec = AGENTS["claude"](run(tmp_path, model="opus"))
    argv = spec.argv
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--system-prompt") + 1] == run(tmp_path).system
    assert argv[argv.index("--tools") + 1] == ""
    config = json.loads(argv[argv.index("--mcp-config") + 1])
    assert config == {"mcpServers": {"rio": run(tmp_path).server}}
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--allowedTools") + 1] == "mcp__rio__python"
    assert argv[-2:] == ["--", "fix it"]
    assert spec.env == {"MCP_TOOL_TIMEOUT": str(MAX_TIMEOUT_S * 1000), "RIO_INBOX_KEY": "k3y"}


def test_codex_turns_off_its_shell_and_adds_rio(tmp_path: Path) -> None:
    argv = AGENTS["codex"](run(tmp_path)).argv
    assert argv[:2] == ["codex", "exec"]
    configs = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
    assert "features.shell_tool=false" in configs
    assert f"mcp_servers.rio.tool_timeout_sec={MAX_TIMEOUT_S}" in configs
    assert f"developer_instructions={json.dumps(run(tmp_path).system)}" in configs
    assert argv[-2:] == ["--", "fix it"]
    assert "-m" not in argv


def test_gemini_settings_and_system_prompt_are_run_files(tmp_path: Path) -> None:
    spec = AGENTS["gemini"](run(tmp_path))
    settings = Path(spec.env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"])
    system = Path(spec.env["GEMINI_SYSTEM_MD"])
    assert settings.parent == system.parent == tmp_path / "run"
    config = json.loads(spec.files[settings])
    assert config["mcpServers"]["rio"]["trust"] is True
    assert config["tools"]["exclude"] == GEMINI_BUILTINS
    assert spec.files[system] == run(tmp_path).system
    assert spec.argv == ["gemini", "--yolo", "--skip-trust", "--prompt=fix it"]


def test_agy_adds_rio_to_the_workspace_mcp_config(tmp_path: Path) -> None:
    spec = AGENTS["agy"](run(tmp_path))
    config = tmp_path / "project/.agents/mcp_config.json"
    assert json.loads(spec.files[config]) == {"mcpServers": {"rio": run(tmp_path).server}}
    assert spec.argv[:2] == ["agy", "-p"]
    assert spec.argv[2].endswith("\nfix it")
    assert "--dangerously-skip-permissions" in spec.argv


def test_launch_restores_replaced_files_and_removes_new_ones(tmp_path: Path) -> None:
    existing = tmp_path / "existing.json"
    existing.write_text("mine")
    created = tmp_path / ".agents" / "mcp_config.json"
    code = (
        f"from pathlib import Path; "
        f"Path({str(tmp_path / 'seen')!r}).write_text("
        f"Path({str(existing)!r}).read_text() + Path({str(created)!r}).read_text()); "
        f"raise SystemExit(4)"
    )
    spec = Launch(argv=[sys.executable, "-c", code], files={existing: "rio", created: "new"})
    assert launch(spec, tmp_path) == 4
    assert (tmp_path / "seen").read_text() == "rionew"
    assert existing.read_text() == "mine"
    assert not created.parent.exists()


def test_launch_passes_env(tmp_path: Path) -> None:
    code = (
        f"import os; from pathlib import Path; "
        f"Path({str(tmp_path / 'x')!r}).write_text(os.environ['RIO_X'] + '\\n')"
    )
    spec = Launch(argv=[sys.executable, "-c", code], env={"RIO_X": "1"})
    assert launch(spec, tmp_path) == 0
    assert (tmp_path / "x").read_text() == "1\n"


def test_missing_cli_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    with pytest.raises(SystemExit) as raised:
        app(["run", "--agent", "codex", "--cwd", str(tmp_path), "task"])
    assert raised.value.code == 1
    assert capsys.readouterr().err == "rio: error: codex is not installed or not on PATH\n"


def test_fallback_path_preserves_user_priority_and_appends_user_bins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    nvm_bin = tmp_path / ".nvm" / "versions" / "node" / "v22.0.0" / "bin"
    nvm_bin.mkdir(parents=True)
    custom = tmp_path / "custom"
    custom.mkdir()
    result = fallback_path(str(custom), home=tmp_path)
    parts = result.split(":")
    assert parts[0] == str(custom)
    assert str(local_bin) in parts
    assert str(nvm_bin) in parts


def test_resolve_launch_finds_cli_in_fallback_bin_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    fake_cli = local_bin / "fake-agent-cli"
    fake_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_cli.chmod(0o755)
    argv, env = resolve_launch(
        Launch(argv=["fake-agent-cli", "--flag"]),
        base_env={"PATH": "/usr/bin:/bin"},
        home=tmp_path,
    )
    assert argv == [str(fake_cli), "--flag"]
    assert str(local_bin) in env["PATH"].split(":")


def test_resolve_launch_does_not_shadow_explicit_user_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "fake-agent-cli").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (local_bin / "fake-agent-cli").chmod(0o755)

    user_bin = tmp_path / "user_bin"
    user_bin.mkdir()
    preferred = user_bin / "fake-agent-cli"
    preferred.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    preferred.chmod(0o755)

    argv, _env = resolve_launch(
        Launch(argv=["fake-agent-cli"]),
        base_env={"PATH": str(user_bin)},
        home=tmp_path,
    )
    assert argv == [str(preferred)]


def test_cli_requires_a_task() -> None:
    with pytest.raises(SystemExit) as error:
        app(["run"])
    assert error.value.code == 2


def test_unknown_agent_is_rejected() -> None:
    with pytest.raises(SystemExit) as error:
        app(["run", "--agent", "cursor", "task"])
    assert error.value.code == 2


def test_markdown_task_file_is_expanded(tmp_path: Path) -> None:
    task_file = tmp_path / "task.md"
    task_file.write_text("fix the parser", encoding="utf-8")
    assert _resolve_task([str(task_file)]) == "fix the parser"


def test_long_task_is_not_treated_as_a_file() -> None:
    task = "Fix README.md " + "x" * 300 + " README.md"
    assert _resolve_task([task]) == task


def test_bare_rio_requires_a_command(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        app([])
    assert error.value.code == 2


def test_thinking_flag_is_forwarded_to_supported_agents(tmp_path: Path) -> None:
    cl = AGENTS["claude"](
        Run(task="t", cwd=tmp_path, home=tmp_path / "r", model="opus", thinking="max")
    )
    assert cl.argv[cl.argv.index("--effort") + 1] == "max"

    cx = AGENTS["codex"](
        Run(task="t", cwd=tmp_path, home=tmp_path / "r", model="o3", thinking="xhigh")
    )
    configs = [cx.argv[i + 1] for i, arg in enumerate(cx.argv) if arg == "-c"]
    assert 'model_reasoning_effort="xhigh"' in configs

    ag = AGENTS["agy"](Run(task="t", cwd=tmp_path, home=tmp_path / "r", thinking="high"))
    assert ag.argv[ag.argv.index("--effort") + 1] == "high"

    # Custom per-agent model catalog in ~/.config/rio/config.json.
    rio_home = tmp_path / "rio-home"
    rio_home.mkdir()
    (rio_home / "config.json").write_text(
        json.dumps({"models": {"claude": ["claude-custom-1"], "unknown": ["x"]}}),
        encoding="utf-8",
    )
    assert agents.load_agent_models(rio_home) == {"claude": ["claude-custom-1"]}


def test_system_prompt_names_a_fresh_inbox_key_rio_mcp_gets_privately(tmp_path: Path) -> None:
    r = run(tmp_path)
    assert "[rio inbox k3y: ...]" in r.system and r.server_env["RIO_INBOX_KEY"] == "k3y"
    assert "k3y" not in json.dumps(r.server)  # the env var, never rio mcp's argv
    a = Run(task="t", cwd=tmp_path, home=tmp_path)
    b = Run(task="t", cwd=tmp_path, home=tmp_path)
    assert len(a.inbox_key) == 8 and a.inbox_key != b.inbox_key
