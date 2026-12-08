"""Launch agent CLIs headless, with Rio's Small Python codemode tool over MCP.

Each CLI keeps its own harness and login. Rio replaces the system prompt where the
CLI allows it, turns off built-in tools where it can, and points the CLI at
``rio mcp`` for the one tool it should use: ``python``.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, Field

from rio.tools import MAX_TIMEOUT_S

PROMPT = """You are a coding agent. You run inside a minimal framework: one loop that \
sends this conversation to you, executes the tools you call, and appends their results. \
Nothing else is decided for you. How you approach the task and how you use your context are \
yours to manage. Complete the task as efficiently and accurately as you can.

Tool: python, from the rio MCP server. Write code using only core Python 3 language features \
and builtins (no stdlib imports). Use open() for files in {cwd}, per-call /tmp, and /rio/ \
(read open("/rio/").read() to discover /rio/fs/, /rio/cmd/, /rio/mcp/, and /rio/skills/). \
{mcp_note}You choose each call's timeout_s.

When the task is done, reply without calling a tool: that reply ends the task, so say what \
was produced and where.
"""

# Gemini CLI built-in tools, turned off so the model uses rio's python tool.
GEMINI_BUILTINS = [
    "run_shell_command",
    "write_file",
    "replace",
    "read_file",
    "read_many_files",
    "glob",
    "grep_search",
    "list_directory",
    "web_fetch",
    "google_web_search",
]


class Launch(BaseModel):
    """How to start one agent CLI: argv, extra environment, and files to write first."""

    argv: list[str]
    env: dict[str, str] = {}
    files: dict[Path, str] = {}


class Run(BaseModel):
    """What every launcher needs to know about the run."""

    task: str
    cwd: Path
    home: Path
    model: str | None = None
    mcp_socket: Path | None = None
    mcp_socket_token: str | None = None
    mcp_servers: list[str] = Field(default_factory=list)

    @property
    def system(self) -> str:
        mcp_note = (
            f"Configured MCP servers under /rio/mcp/: {', '.join(self.mcp_servers)}. "
            if self.mcp_servers
            else ""
        )
        return PROMPT.format(cwd=self.cwd, mcp_note=mcp_note)

    @property
    def server_env(self) -> dict[str, str]:
        """Private env vars forwarded to the agent CLI / ``rio mcp`` child."""
        if self.mcp_socket is not None and self.mcp_socket_token:
            return {"RIO_MCP_SOCKET_TOKEN": self.mcp_socket_token}
        return {}

    @property
    def server(self) -> dict[str, object]:
        """The stdio command that starts ``rio mcp`` for this run."""
        args = ["mcp", "--cwd", str(self.cwd), "--out", str(self.home / "out")]
        if self.mcp_socket is not None:
            args += ["--mcp-socket", str(self.mcp_socket)]
        # The installed script, not `python -m rio`: Gemini security-checks interpreter
        # arguments as script paths.
        script = Path(sys.executable).with_name("rio")
        if script.is_file():
            return {"command": str(script), "args": args}
        return {"command": sys.executable, "args": ["-m", "rio", *args]}


def claude(run: Run) -> Launch:
    argv = [
        "claude",
        "-p",
        run.task,
        "--system-prompt",
        run.system,
        "--tools",
        "",
        "--mcp-config",
        json.dumps({"mcpServers": {"rio": run.server}}),
        "--strict-mcp-config",
    ]
    if run.model:
        argv += ["--model", run.model]
    return Launch(
        argv=[*argv, "--allowedTools", "mcp__rio__python"],
        env={"MCP_TOOL_TIMEOUT": str(MAX_TIMEOUT_S * 1000), **run.server_env},
    )


def codex(run: Run) -> Launch:
    server = run.server
    argv = [
        "codex",
        "exec",
        "--skip-git-repo-check",
        "--dangerously-bypass-approvals-and-sandbox",
        "-C",
        str(run.cwd),
        "-c",
        f"developer_instructions={json.dumps(run.system)}",
        "-c",
        "features.shell_tool=false",
        "-c",
        "features.unified_exec=false",
        "-c",
        f"mcp_servers.rio.command={json.dumps(server['command'])}",
        "-c",
        f"mcp_servers.rio.args={json.dumps(server['args'])}",
        "-c",
        f"mcp_servers.rio.tool_timeout_sec={MAX_TIMEOUT_S}",
    ]
    if run.model:
        argv += ["-m", run.model]
    return Launch(argv=[*argv, "--", run.task], env=run.server_env)


def gemini(run: Run) -> Launch:
    settings = run.home / "gemini-settings.json"
    system = run.home / "system.md"
    argv = ["gemini", "--yolo", "--skip-trust", f"--prompt={run.task}"]
    if run.model:
        argv += ["--model", run.model]
    config = {
        "mcpServers": {"rio": {**run.server, "trust": True, "timeout": MAX_TIMEOUT_S * 1000}},
        "tools": {"exclude": GEMINI_BUILTINS},
    }
    return Launch(
        argv=argv,
        env={
            "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(settings),
            "GEMINI_SYSTEM_MD": str(system),
            **run.server_env,
        },
        files={settings: json.dumps(config, indent=1), system: run.system},
    )


def agy(run: Run) -> Launch:
    # Antigravity reads MCP servers from the workspace; Rio restores the file afterwards.
    config = run.cwd / ".agents" / "mcp_config.json"
    argv = ["agy", "-p", f"{run.system}\n{run.task}", "--dangerously-skip-permissions"]
    if run.model:
        argv += ["--model", run.model]
    return Launch(
        argv=[*argv, "--print-timeout", "0s"],
        env=run.server_env,
        files={config: json.dumps({"mcpServers": {"rio": run.server}}, indent=1)},
    )


AGENTS: dict[str, Callable[[Run], Launch]] = {
    "claude": claude,
    "codex": codex,
    "gemini": gemini,
    "agy": agy,
}
