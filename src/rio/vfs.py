"""Plan 9-style Open Agent File System (OAFS v1) mounted at ``/`` for ``open()``.

Each directory follows a Plan 9 or Inferno manual page:

- ``/dev/{null,pid,random,sysname,time,user}`` — ``cons(3)``
- ``/env/NAME`` — ``env(3)``, secrets filtered
- ``/cmd/`` — Inferno ``cmd(3)`` (see ``rio.cmd``)
- ``/net/`` — ``ip(3)`` and ``ndb(8)`` (see ``rio.net``)
- ``/mnt/`` — ``mcp/<server>/<tool>``, ``skills/``, ``inbox``, ``ext/<tool>``, extension mounts

Reading a directory lists it. A write is one message; a read on the same file
returns the reply.
"""

from __future__ import annotations

import ast
import difflib
import getpass
import json
import os
import platform
import secrets
import time
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rio._util import (
    CallScope,
    assert_no_symlink_escape,
    ensure_private_dir,
    write_private_bytes,
)
from rio.cmd import CMD_FILES, CmdManager
from rio.inbox import (
    DEFAULT_WAIT_TIMEOUT_S,
    EventInbox,
)
from rio.mcp_client import McpClient, McpClientError
from rio.mcp_skills import SkillCatalog
from rio.net import (
    NET_PROTOS,
    NetManager,
    NetProto,
    parse_proto,
)
from rio.shellenv import filter_env

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext

OAFS_ROOTS = ("dev", "env", "cmd", "net", "mnt")
_DEV_FILES = ("null", "pid", "random", "sysname", "time", "user")

ROOT_INDEX = "".join(f"{name}/\n" for name in (*OAFS_ROOTS, "tmp"))

_NET_CONN_FILES = ("ctl", "data", "listen", "local", "remote", "status")
MAX_SCRATCH_FILE_BYTES = 256 * 1024  # 256 KiB per scratch file
MAX_SCRATCH_TOTAL_BYTES = 1024 * 1024  # 1 MiB total per run


def _suggest(name: str, candidates: Iterable[str]) -> str:
    matches = difflib.get_close_matches(name, list(candidates), n=3, cutoff=0.5)
    if not matches:
        return ""
    return f" Did you mean: {', '.join(matches)}?"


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


def _split_oafs_path(path: str) -> tuple[list[str], bool]:
    """Validate and split a Plan 9 OAFS virtual path into clean segments and trailing-slash flag."""
    if "\x00" in path or not path.startswith("/"):
        raise PermissionError(f"Invalid virtual path: {path!r}")
    trailing_slash = path.endswith("/")
    rel = path.strip("/")
    if not rel:
        return [], True
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise PermissionError(f"Path traversal not allowed in OAFS: {path!r}")
    return parts, trailing_slash


class RioVfs:
    """Host backing store for Plan 9 OAFS v1 ``open('/...')`` inside Small Python."""

    def __init__(
        self,
        cwd: Path,
        mcp_client: McpClient,
        cmd_manager: CmdManager,
        skills: SkillCatalog | None = None,
        inbox: EventInbox | None = None,
        extensions: ExtensionRuntime | None = None,
        ext_ctx: ExtensionContext | None = None,
        net_manager: NetManager | None = None,
        scratch_dir: Path | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.mcp_client = mcp_client
        self.cmd_manager = cmd_manager
        self.net_manager = net_manager if net_manager is not None else NetManager()
        self.skills = skills if skills is not None else SkillCatalog(self.cwd)
        self.inbox = inbox
        self.extensions = extensions
        self.ext_ctx = ext_ctx
        self.scratch_dir: Path | None = (
            scratch_dir.resolve()
            if scratch_dir is not None
            else (inbox.run_dir / "scratch" if inbox is not None else None)
        )

    def _root_index(self) -> str:
        return ROOT_INDEX

    def _read_mnt_index(self) -> str:
        names = ["mcp/", "skills/", "inbox"]
        if self.scratch_dir is not None:
            names.append("scratch/")
        if self.extensions is not None:
            if self.extensions.codemode_tools():
                names.append("ext/")
            names += [f"{mount.namespace}/" for mount in self.extensions.vfs_mounts()]
        return "".join(f"{name}\n" for name in names)

    def read(self, path: str, scope: CallScope | None = None) -> str:
        """Handle read-only ``open('/...', 'r').read()`` for Plan 9 OAFS v1.

        Blocking reads (``wait``, ``listen``, ``data``) end at ``scope``'s deadline or cancel.
        """
        parts, trailing_slash = _split_oafs_path(path)
        if not parts:
            return self._root_index()
        namespace, rest = parts[0], parts[1:]
        if namespace == "dev":
            return self._read_dev(rest)
        if namespace == "env":
            return self._read_env(rest)
        if namespace == "cmd":
            return self._read_cmd(rest, scope)
        if namespace == "net":
            return self._read_net(rest, scope)
        if namespace == "mnt":
            return self._read_mnt(rest, trailing_slash=trailing_slash, path=path, scope=scope)
        raise FileNotFoundError(f"No such virtual path: {path}")

    def _read_mnt(
        self, rest: list[str], *, trailing_slash: bool, path: str, scope: CallScope | None
    ) -> str:
        if not rest:
            return self._read_mnt_index()
        mount, sub = rest[0], rest[1:]
        if mount == "mcp":
            return self._read_mcp(sub)
        if mount == "skills":
            return self._read_skills(sub, trailing_slash=trailing_slash)
        if mount == "inbox":
            return self._read_inbox(sub, scope)
        if mount == "scratch":
            return self._read_scratch(sub)
        if mount == "ext":
            return self._read_ext(sub)
        if self.extensions is not None and self.ext_ctx is not None:
            provider = self.extensions.get_vfs(mount)
            if provider is not None:
                return provider.read(sub, trailing_slash, self.ext_ctx)
        raise FileNotFoundError(f"No such mount path: {path}")

    def exec_write(self, path: str, payload: str, scope: CallScope | None = None) -> str:
        """Handle writes to writable OAFS command, proc, net, dev, and mounted endpoints."""
        parts, trailing_slash = _split_oafs_path(path)
        if parts and not trailing_slash:
            namespace, rest = parts[0], parts[1:]
            if namespace == "dev" and rest == ["null"]:
                return ""
            if namespace == "cmd":
                return self._write_cmd(rest, payload, path)
            if namespace == "net":
                return self._write_net(rest, payload, path, scope)
            if namespace == "mnt" and rest:
                mount, sub = rest[0], rest[1:]
                if mount == "mcp":
                    return self._write_mcp(sub, payload, path, scope)
                if mount == "scratch" and sub:
                    return self._write_scratch(sub, payload)
                if mount == "ext" and len(sub) == 1:
                    return self._write_ext(sub[0], payload)
                if self.extensions is not None and self.ext_ctx is not None:
                    provider = self.extensions.get_vfs(mount)
                    if provider is not None:
                        if provider.write is None:
                            raise PermissionError(f"Permission denied: {path}")
                        return provider.write(sub, payload, self.ext_ctx)
        raise PermissionError(f"Permission denied: {path}")

    def _read_dev(self, rest: list[str]) -> str:
        if not rest:
            return "\n".join(_DEV_FILES) + "\n"
        if len(rest) == 1:
            name = rest[0]
            if name == "null":
                return ""
            if name == "time":
                # cons(3): seconds, nanoseconds, ticks, ticks per second.
                ns = time.time_ns()
                return f"{ns // 1_000_000_000} {ns} {ns} 1000000000\n"
            if name == "random":
                return secrets.token_hex(32) + "\n"
            if name == "pid":
                return f"{os.getpid()}\n"
            if name == "user":
                try:
                    user = getpass.getuser() or "rio"
                except (KeyError, OSError):
                    user = "rio"
                return f"{user}\n"
            if name == "sysname":
                return f"{platform.node()}\n"
        raise FileNotFoundError(f"No such device: /dev/{'/'.join(rest)}")

    def _read_env(self, rest: list[str]) -> str:
        backend = self.extensions.backend() if self.extensions is not None else None
        raw_env = (
            backend.env(self.ext_ctx)
            if backend is not None and backend.env is not None and self.ext_ctx is not None
            else os.environ
        )
        safe = filter_env(raw_env, self.cmd_manager.env_policy)
        if not rest:
            names = sorted(safe)
            return "\n".join(names) + ("\n" if names else "")
        if len(rest) == 1 and rest[0] in safe:
            return safe[rest[0]]
        raise FileNotFoundError(f"No such environment variable: /env/{'/'.join(rest)}")

    def _write_cmd(self, rest: list[str], payload: str, path: str) -> str:
        # Writing to clone is writing to the new directory's ctl (cmd(3) clone opens ctl).
        if rest == ["clone"]:
            n = self.cmd_manager.clone()
            self.cmd_manager.ctl(n, payload)
            return f"{n}\n"
        if len(rest) == 2 and rest[1] == "ctl":
            self.cmd_manager.ctl(rest[0], payload)
            return ""
        raise PermissionError(f"Permission denied: {path}")

    def _write_mcp(
        self, rest: list[str], payload: str, path: str, scope: CallScope | None = None
    ) -> str:
        if len(rest) == 2:
            server, tool = rest
            args = parse_call_args(payload)
            try:
                result = self.mcp_client.call_server_tool(server, tool, args, scope)
            except McpClientError as exc:
                raise OSError(str(exc)) from None
            return repr(result)
        raise PermissionError(f"Permission denied: {path}")

    def _parse_net_proto(self, raw: str) -> NetProto:
        proto = parse_proto(raw)
        if proto is not None:
            return proto
        raise FileNotFoundError(f"Unknown net protocol: /net/{raw}")

    def _read_net(self, rest: list[str], scope: CallScope | None = None) -> str:
        backend = self.extensions.backend() if self.extensions is not None else None
        if backend is not None and backend.net is not None and self.ext_ctx is not None:
            return backend.net.read(rest, scope, self.ext_ctx)
        if not rest:
            return "cs\ndns\n" + "".join(f"{proto}/\n" for proto in NET_PROTOS)
        if rest in (["cs"], ["dns"]):
            raise PermissionError(f"Write a query to /net/{rest[0]} in 'r+' mode before reading")
        proto = self._parse_net_proto(rest[0])
        if len(rest) == 1:
            entries = [
                "clone",
                *(f"{info.conn_id}/" for info in self.net_manager.list_proto(proto)),
            ]
            return "\n".join(entries) + "\n"
        if rest[1] == "clone" and len(rest) == 2:
            return self.net_manager.clone(proto)
        conn_id = rest[1]
        if len(rest) == 2:
            self.net_manager.status(proto, conn_id)  # verify connection exists
            files = (
                _NET_CONN_FILES
                if proto == "tcp"
                else tuple(f for f in _NET_CONN_FILES if f != "listen")
            )
            return "\n".join(files) + "\n"
        if len(rest) == 3:
            sub = rest[2]
            if sub == "status":
                return self.net_manager.status(proto, conn_id)
            if sub == "local":
                return self.net_manager.local(proto, conn_id)
            if sub == "remote":
                return self.net_manager.remote(proto, conn_id)
            if sub == "data":
                return self.net_manager.read_data(proto, conn_id, _max_wait(scope, _net_path(rest)))
            if sub == "listen":
                return self.net_manager.listen(proto, conn_id, _max_wait(scope, _net_path(rest)))
            if sub == "ctl":
                raise PermissionError(f"Virtual file is write-only: /net/{proto}/{conn_id}/ctl")
        raise FileNotFoundError(f"No such net path: /net/{'/'.join(rest)}")

    def _write_net(
        self, rest: list[str], payload: str, path: str, scope: CallScope | None = None
    ) -> str:
        backend = self.extensions.backend() if self.extensions is not None else None
        if backend is not None and backend.net is not None and self.ext_ctx is not None:
            return backend.net.write(rest, payload, scope, self.ext_ctx)
        if rest == ["cs"]:
            return self.net_manager.cs(payload)
        if rest == ["dns"]:
            return self.net_manager.dns(payload)
        if len(rest) >= 2:
            proto = self._parse_net_proto(rest[0])
            if rest[1] == "clone" and len(rest) == 2:
                return self.net_manager.clone(proto, initial_ctl=payload)
            if len(rest) == 3:
                conn_id, sub = rest[1], rest[2]
                if sub == "ctl":
                    return self.net_manager.ctl(proto, conn_id, payload)
                if sub == "data":
                    return self.net_manager.write_data(proto, conn_id, payload)
        raise PermissionError(f"Permission denied: {path}")

    def _read_ext(self, rest: list[str]) -> str:
        tools = self.extensions.codemode_tools() if self.extensions is not None else []
        if not rest:
            return "".join(f"{info.name}\n" for info in tools)
        if len(rest) == 1:
            name = rest[0]
            for info in tools:
                if info.name == name:
                    return (
                        f"tool: {info.name}\n"
                        f"extension: {info.extension}\n"
                        f"description: {info.description}\n"
                        f"input_schema: {info.input_schema!r}\n"
                        f'call: with open("/mnt/ext/{info.name}", "r+") as f: '
                        "f.write(repr({...})); result = eval(f.read())\n"
                    )
            hint = _suggest(name, (info.name for info in tools))
            raise FileNotFoundError(
                f"Unknown extension tool: {name}.{hint}"
                if hint
                else f"Unknown extension tool: {name}"
            )
        raise FileNotFoundError(f"No such extension path: /mnt/ext/{'/'.join(rest)}")

    def _write_ext(self, tool_name: str, payload: str) -> str:
        if self.extensions is None or self.ext_ctx is None:
            raise FileNotFoundError(f"Unknown extension tool: {tool_name}")
        args = parse_call_args(payload)
        try:
            result = self.extensions.execute_tool(tool_name, args, self.ext_ctx)
        except KeyError:
            hint = _suggest(tool_name, (info.name for info in self.extensions.codemode_tools()))
            msg = (
                f"Unknown extension tool: {tool_name}.{hint}"
                if hint
                else f"Unknown extension tool: {tool_name}"
            )
            raise FileNotFoundError(msg) from None
        return repr(result)

    def _require_scratch(self) -> Path:
        if self.scratch_dir is None:
            raise FileNotFoundError("Scratch store is not enabled for this runtime")
        return ensure_private_dir(self.scratch_dir)

    def _scratch_target(self, rest: list[str]) -> Path:
        root = self._require_scratch()
        target = root.joinpath(*rest)
        assert_no_symlink_escape(target, root)
        return target

    def _read_scratch(self, rest: list[str]) -> str:
        root = self._require_scratch()
        if not rest:
            names = sorted(
                c.name + "/" if c.is_dir() else c.name for c in root.iterdir() if not c.is_symlink()
            )
            return "".join(f"{name}\n" for name in names)
        target = self._scratch_target(rest)
        if target.is_dir():
            names = sorted(
                c.name + "/" if c.is_dir() else c.name
                for c in target.iterdir()
                if not c.is_symlink()
            )
            return "".join(f"{name}\n" for name in names)
        if not target.is_file():
            raise FileNotFoundError(f"No such scratch file: /mnt/scratch/{'/'.join(rest)}")
        return target.read_text(encoding="utf-8", errors="replace")

    def _write_scratch(self, rest: list[str], payload: str) -> str:
        root = self._require_scratch()
        data = payload.encode("utf-8")
        if len(data) > MAX_SCRATCH_FILE_BYTES:
            raise ValueError(f"Scratch file exceeds {MAX_SCRATCH_FILE_BYTES} bytes limit")
        target = self._scratch_target(rest)
        if target.is_dir():
            raise IsADirectoryError(
                f"Cannot overwrite scratch directory: /mnt/scratch/{'/'.join(rest)}"
            )
        existing_size = target.stat().st_size if target.is_file() else 0
        total = sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and not p.is_symlink())
        if total - existing_size + len(data) > MAX_SCRATCH_TOTAL_BYTES:
            raise ValueError(f"Scratch store exceeds {MAX_SCRATCH_TOTAL_BYTES} bytes total limit")
        ensure_private_dir(target.parent)
        write_private_bytes(target, data, mode=0o600)
        return f"ok {len(data)}\n"

    def _require_inbox(self) -> EventInbox:
        if self.inbox is None:
            raise OSError("Event inbox is not enabled for this runtime")
        return self.inbox

    def _read_inbox(self, rest: list[str], scope: CallScope | None = None) -> str:
        """Like a plumber port: a read returns new messages, blocking until one arrives."""
        if rest:
            raise FileNotFoundError(f"No such file: /mnt/inbox/{'/'.join(rest)}")
        inbox = self._require_inbox()
        timeout_s = DEFAULT_WAIT_TIMEOUT_S
        if scope is not None:
            timeout_s = min(timeout_s, int(scope.check("/mnt/inbox")))
            if timeout_s < 1:
                return ""
        return "".join(f"[{e.sender}] {e.body}\n" for e in inbox.wait(timeout_s))

    def _read_cmd(self, rest: list[str], scope: CallScope | None = None) -> str:
        cmds = self.cmd_manager
        if not rest:
            return "clone\n" + "".join(f"{n}/\n" for n in cmds.ids())
        if rest == ["clone"]:
            return cmds.clone() + "\n"
        n, sub = rest[0], rest[1:]
        cmds.info(n)  # raises FileNotFoundError for unknown n
        if not sub:
            return "".join(f"{name}\n" for name in CMD_FILES)
        if sub == ["ctl"]:
            return f"{n}\n"
        if sub == ["data"]:
            return cmds.data(n, scope)
        if sub == ["stderr"]:
            return cmds.stderr(n, scope)
        if sub == ["wait"]:
            return cmds.wait(n, scope)
        if sub == ["status"]:
            return cmds.status(n)
        raise FileNotFoundError(f"No such file: /cmd/{'/'.join(rest)}")

    def _read_mcp(self, rest: list[str]) -> str:
        if not rest:
            return "".join(f"{name}/\n" for name in sorted(self.mcp_client.servers))
        server = rest[0]
        if server not in self.mcp_client.servers:
            hint = _suggest(server, self.mcp_client.servers)
            msg = (
                f"Unknown MCP server: {server}.{hint}" if hint else f"Unknown MCP server: {server}"
            )
            raise FileNotFoundError(msg)
        try:
            tools = self.mcp_client.server_tools(server)
        except McpClientError as exc:
            raise OSError(str(exc)) from None
        if len(rest) == 1:
            return "".join(f"{entry.get('name', '')}\n" for entry in tools)
        if len(rest) == 2:
            tool_name = rest[1]
            for entry in tools:
                if str(entry.get("name", "")) == tool_name:
                    schema = entry.get("inputSchema", {})
                    desc = str(entry.get("description", ""))
                    return (
                        f"tool: {server}.{tool_name}\n"
                        f"description: {desc}\n"
                        f"input_schema: {schema!r}\n"
                        f'call: with open("/mnt/mcp/{server}/{tool_name}", "r+") as f: '
                        "f.write(repr({...})); result = eval(f.read())\n"
                    )
            hint = _suggest(tool_name, (str(e.get("name", "")) for e in tools))
            msg = (
                f"Unknown MCP tool: {server}.{tool_name}.{hint}"
                if hint
                else f"Unknown MCP tool: {server}.{tool_name}"
            )
            raise FileNotFoundError(msg)
        raise FileNotFoundError(f"No such MCP path: /mnt/mcp/{'/'.join(rest)}")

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
            return "".join(f"{line}\n" for line in lines)
        source = rest[0]
        sub = "/".join(rest[1:])
        if not sub:
            raise FileNotFoundError(f"Specify a skill file under /mnt/skills/{source}/")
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


def _net_path(rest: list[str]) -> str:
    return "/net/" + "/".join(rest)


def _max_wait(scope: CallScope | None, what: str) -> float | None:
    return None if scope is None else scope.check(what)


def _format_dir_resources(resources: list[dict[str, Any]]) -> str:
    lines = [
        f"{r['name']}/" if r.get("mimeType") == "inode/directory" else str(r["name"])
        for r in resources
    ]
    return "\n".join(lines) + ("\n" if lines else "")
