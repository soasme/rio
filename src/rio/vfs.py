"""Plan-9-style virtual filesystem under ``/rio/`` for Small Python's ``open()``.

Provides progressive disclosure and MCP tool invocation using only Python's
builtin ``open()`` — zero custom globals in the Small Python runtime:

- ``/rio/`` — index of virtual namespaces (``fs/``, ``mcp/``, ``skills/``)
- ``/rio/fs/[dir]`` — list files and subdirectories inside ``cwd``
- ``/rio/mcp/`` — list configured external MCP server names
- ``/rio/mcp/<server>/`` — list tool names and summaries on ``<server>``
- ``/rio/mcp/<server>/<tool>`` (read) — full description and input schema
- ``/rio/mcp/<server>/<tool>`` (r+/w+) — write JSON or Python dict literal,
  read ``repr(result)`` (auto-executes on ``read()``)
- ``/rio/skills/`` — list local and remote ``ext-skills`` entries
- ``/rio/skills/<source>/<path>`` — read skill file (SHA-256 verified for remote)
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

from rio.mcp_client import McpClient, McpClientError
from rio.mcp_skills import SkillCatalog

_IGNORED_FS = frozenset({".git", "__pycache__"})

ROOT_INDEX = (
    "/rio/fs/      list directory entries inside cwd (e.g. open('/rio/fs/').read())\n"
    "/rio/mcp/     configured MCP servers (read /rio/mcp/<server>/, /rio/mcp/<server>/<tool>;"
    " open(..., 'r+'), write(repr(args)), eval(read()) to call)\n"
    "/rio/skills/  available Agent Skills (read /rio/skills/<source>/<path>)\n"
)


def parse_call_args(payload: str) -> dict[str, Any]:
    """Parse an MCP call payload written as JSON or a Python dict literal."""
    text = payload.strip()
    if not text:
        return {}
    parsed: Any
    try:
        parsed = json.loads(text)
    except ValueError:
        try:
            parsed = ast.literal_eval(text)
        except (SyntaxError, ValueError) as exc:
            raise ValueError(f"Invalid MCP call arguments: {exc}") from None
    if not isinstance(parsed, dict):
        raise ValueError("MCP call arguments must be a dict")
    return parsed


def _split_rio_path(path: str) -> tuple[list[str], bool]:
    """Validate and split a ``/rio/...`` path into clean segments and trailing-slash flag."""
    if "\x00" in path or not (path == "/rio" or path.startswith("/rio/")):
        raise PermissionError(f"Invalid virtual path: {path!r}")
    trailing_slash = path.endswith("/")
    rel = path[4:].strip("/")
    if not rel:
        return [], True
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PermissionError(f"Path traversal not allowed in /rio/: {path!r}")
    return parts, trailing_slash


class RioVfs:
    """Host backing store for ``open('/rio/...')`` inside Small Python."""

    def __init__(
        self,
        cwd: Path,
        mcp_client: McpClient,
        skills: SkillCatalog | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.mcp_client = mcp_client
        self.skills = skills if skills is not None else SkillCatalog(self.cwd)

    def read(self, path: str) -> str:
        """Handle read-only ``open('/rio/...', 'r').read()`` for progressive disclosure."""
        parts, trailing_slash = _split_rio_path(path)
        if not parts:
            return ROOT_INDEX
        namespace, rest = parts[0], parts[1:]
        if namespace == "fs":
            return self._read_fs(rest)
        if namespace == "mcp":
            return self._read_mcp(rest)
        if namespace == "skills":
            return self._read_skills(rest, trailing_slash=trailing_slash)
        raise FileNotFoundError(f"No such virtual path: {path}")

    def exec_write(self, path: str, payload: str) -> str:
        """Handle ``open('/rio/mcp/<server>/<tool>', 'r+')`` write-then-read RPC."""
        parts, trailing_slash = _split_rio_path(path)
        if len(parts) != 3 or parts[0] != "mcp" or trailing_slash:
            raise PermissionError(
                f"Virtual path is read-only (only /rio/mcp/<server>/<tool> is callable): {path}"
            )
        _, server, tool = parts
        args = parse_call_args(payload)
        try:
            result = self.mcp_client.call(f"{server}.{tool}", args)
        except McpClientError as exc:
            raise OSError(str(exc)) from None
        return repr(result)

    def _read_fs(self, rest: list[str]) -> str:
        target = (self.cwd.joinpath(*rest)).resolve() if rest else self.cwd
        try:
            target.relative_to(self.cwd)
        except ValueError:
            raise PermissionError("Path escapes working directory") from None
        if not target.exists():
            raise FileNotFoundError(f"No such directory: /rio/fs/{'/'.join(rest)}")
        if not target.is_dir():
            raise NotADirectoryError(
                f"Not a directory (use open({ '/'.join(rest)!r }) directly to read files)"
            )
        entries: list[str] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
            if child.name in _IGNORED_FS:
                continue
            entries.append(f"{child.name}/" if child.is_dir() else child.name)
        return "\n".join(entries) + ("\n" if entries else "")

    def _read_mcp(self, rest: list[str]) -> str:
        if not rest:
            names = sorted(self.mcp_client.servers)
            if not names:
                return "(no MCP servers configured)\n"
            return "\n".join(f"{name}/" for name in names) + "\n"
        server = rest[0]
        if server not in self.mcp_client.servers:
            raise FileNotFoundError(f"Unknown MCP server: {server}")
        try:
            tools = self.mcp_client.server_tools(server)
        except McpClientError as exc:
            raise OSError(str(exc)) from None
        if len(rest) == 1:
            lines = []
            for entry in tools:
                name = str(entry.get("name", ""))
                first = str(entry.get("description", "")).splitlines()[0:1]
                desc = first[0] if first else ""
                lines.append(f"{name}\t{desc}" if desc else name)
            return "\n".join(lines) + ("\n" if lines else "")
        if len(rest) == 2:
            tool_name = rest[1]
            for entry in tools:
                if str(entry.get("name", "")) == tool_name:
                    schema = entry.get("inputSchema", {})
                    desc = str(entry.get("description", ""))
                    return (
                        f"tool: {server}.{tool_name}\n"
                        f"description: {desc}\n"
                        f"input_schema: {repr(schema)}\n"
                        f'call: with open("/rio/mcp/{server}/{tool_name}", "r+") as f: '
                        "f.write(repr({...})); result = eval(f.read())\n"
                    )
            raise FileNotFoundError(f"Unknown MCP tool: {server}.{tool_name}")
        raise FileNotFoundError(f"No such MCP path: /rio/mcp/{'/'.join(rest)}")

    def _read_skills(self, rest: list[str], *, trailing_slash: bool) -> str:
        if not rest:
            lines: list[str] = []
            for item in self.skills.list_skills()["skills"]:
                uri = str(item["uri"]).removeprefix("skill://")
                fm = item.get("frontmatter", {})
                desc = str(fm.get("description", "")) if isinstance(fm, dict) else ""
                lines.append(f"local/{uri}\t{desc}" if desc else f"local/{uri}")
            for remote in self.mcp_client.skills():
                uri = str(remote["uri"]).removeprefix("skill://")
                srv = str(remote["server"])
                desc = str(remote.get("description", ""))
                lines.append(f"{srv}/{uri}\t{desc}" if desc else f"{srv}/{uri}")
            if not lines:
                return "(no skills available)\n"
            return "\n".join(lines) + "\n"
        source = rest[0]
        sub = "/".join(rest[1:])
        if not sub:
            raise FileNotFoundError(f"Specify a skill file under /rio/skills/{source}/")
        uri = f"skill://{sub}"
        if source == "local":
            if trailing_slash:
                listing = self.skills.read_directory(uri)
                if listing is None:
                    raise FileNotFoundError(f"Unknown local skill directory: {sub}")
                return _format_dir_resources(listing["resources"])
            found = self.skills.read_resource(uri)
            if found is None:
                listing = self.skills.read_directory(uri)
                if listing is not None:
                    return _format_dir_resources(listing["resources"])
                raise FileNotFoundError(f"Unknown local skill resource: {sub}")
            first = found["contents"][0]
            return str(first.get("text", first.get("blob", "")))
        if source not in self.mcp_client.servers:
            raise FileNotFoundError(f"Unknown skill server: {source}")
        try:
            if trailing_slash:
                entries = self.mcp_client.read_skill_dir(source, uri)
                return _format_dir_resources(entries)
            return self.mcp_client.read_skill(source, uri)
        except McpClientError as exc:
            raise OSError(str(exc)) from None


def _format_dir_resources(resources: list[dict[str, Any]]) -> str:
    lines = [
        f"{r['name']}/" if r.get("mimeType") == "inode/directory" else str(r["name"])
        for r in resources
    ]
    return "\n".join(lines) + ("\n" if lines else "")
