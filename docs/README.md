# Rio Documentation

Rio runs coding agent CLIs (Claude Code, Codex, Gemini CLI, Antigravity) headless with Small Python codemode over a Plan 9-style [Open Agent File System (OAFS v1)](oafs.md), MCP extensions, ACP v1 for editors, and a Python Extension API.

Published site: [soasme.github.io/rio](https://soasme.github.io/rio/) · Bundled inside codemode at `/doc/`.

## Getting Started

- [Quick Start](quickstart.md) — install Rio, run your first task, add MCP servers, and wire ACP.
- [CLI Reference](cli.md) — `rio run`, `rio mcp`, `rio acp`, `rio ext`, `rio snapshot`, `rio steer`, `rio version`.
- [Settings](settings.md) — `~/.rio/config.json` (`env_policy`, `net_policy`, `hooks`, `snapshots`, `models`, `extensions`) and `~/.rio/mcp.json`.
- [Agent CLIs](agents.md) — how Rio drives Claude Code, Codex, Gemini CLI, and Antigravity headless.

## Core Protocols & Runtime

- [Open Agent File System (OAFS v1)](oafs.md) — Plan 9 virtual filesystem specification at `/` (`/fs/`, `/dev/`, `/env/`, `/cmd/`, `/proc/`, `/net/`, `/srv/`, `/mnt/`, `/doc/`).
- [Small Python Codemode](codemode.md) — the `python` MCP tool (`std=False`, builtins only, model-chosen timeout, bounded output).
- [MCP & Extensions](mcp.md) — stdio MCP server, OAuth Client Credentials (`ext-auth`), async Tasks (`ext-tasks`), and live MCP notifications.
- [ACP v1 (Editors)](acp.md) — run Rio from Zed, JetBrains, or any ACP v1 client over stdio JSON-RPC.

## Extensibility & Customization

- [Extensions API (v1)](extensions.md) — lifecycle hooks, custom tools, custom `/mnt/<ns>/` VFS mounts, workflow commands, and flags.
- [Skills](skills.md) — Agent Skills (`SKILL.md`), local discovery, remote `ext-skills` SHA-256 verification, and `/mnt/skills/`.
- [Steering & Event Inbox](steering.md) — human steering (`rio steer`), peer-agent coordination, live MCP notifications, and `/mnt/inbox/`.
- [Python SDK](sdk.md) — embed Small Python codemode, OAFS v1, extensions, and MCP/ACP servers in Python.

## Architecture & Verification

- [Architecture](architecture.md) — module boundaries, data flow, run directories, and safety model.
- [Formal Verification](verification.md) — 21 Temporal Typing models checked by Tanny and Lean 4 behavior proofs.
- [Evaluations](../evals/README.md) — isolated Docker coding evaluations and grader calibration.

## Examples & Packages

- [examples/extensions/](../examples/extensions/) — sample extensions (`plan_guard.py`, `notes_vfs.py`).
- [examples/sdk/](../examples/sdk/) — programmatic SDK scripts (`01_minimal.py`, `02_custom_vfs_and_hooks.py`).
- [rio.cli](../src/rio/cli/README.md) — task startup, MCP/ACP serving, and command dispatch.
