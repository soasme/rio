"""Plan 9-style Open Agent File System (OAFS v1) mounted at ``/`` for ``open()``.

Provides progressive disclosure, devices, environment, asynchronous commands,
process control, networking, service registry, mounted services, and docs
using only Python's builtin ``open()`` — zero custom globals in Small Python:

- ``/`` — root index of OAFS v1 namespaces
- ``/fs/[dir]`` — list files and subdirectories inside ``cwd``
- ``/dev/{null,time,random,pid,user,sysname,wd,osversion}`` — Plan 9 ``cons(3)`` devices
- ``/env/[NAME]`` — read-only secret-scrubbed session environment (Plan 9 ``env(3)``)
- ``/cmd/`` — submit, inspect, stream, await, or cancel async command jobs
- ``/proc/<pid>/{status,args,cwd,fd,output,wait,ctl,note,notepg}`` — Plan 9 ``proc(3)``
- ``/net/{cs,dns,tcp,udp,tls}`` — Plan 9 ``ip(3)`` / ``ndb(8)`` networking
- ``/srv/{oafs,mcp/*,ext/*,vfs/*,peer/*}`` — Plan 9 ``srv(3)`` registry & OAFS manifest
- ``/mnt/`` — Plan 9 mounted services:
  - ``/mnt/mcp/<server>/<tool>`` (read / r+) — lazy discovery and MCP tool RPC
  - ``/mnt/skills/<source>/<path>`` — local and SHA-256 verified remote ``ext-skills``
  - ``/mnt/inbox/`` — live steering and MCP server event inbox
  - ``/mnt/ext/<tool>`` — extension tools
  - ``/mnt/<ns>/`` — custom extension VFS mounts
- ``/doc/`` — built-in Markdown docs including OAFS v1 spec (``/doc/oafs``)
"""

from __future__ import annotations

import ast
import getpass
import json
import os
import platform
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rio._util import CallScope
from rio.cmd import (
    MAX_CMD_OUTPUT_BYTES,
    PLAN9_STATES,
    CmdManager,
    parse_cmd_request,
)
from rio.inbox import (
    DEFAULT_WAIT_TIMEOUT_S,
    EventInbox,
    EventRecord,
    parse_steer_params,
)
from rio.mcp_client import McpClient, McpClientError
from rio.mcp_skills import SkillCatalog
from rio.net import (
    MAX_NET_CONNS,
    MAX_NET_READ_BYTES,
    MAX_NET_WRITE_BYTES,
    NET_PROTOS,
    NetManager,
    NetProto,
    parse_proto,
)
from rio.shellenv import filter_env
from rio.version import current_version

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext

OAFS_VERSION = 1
OAFS_ROOTS = ("fs", "dev", "env", "cmd", "proc", "net", "srv", "mnt", "doc")
_IGNORED_FS = frozenset({".git", "__pycache__"})
_DEV_FILES = ("null", "osversion", "pid", "random", "sysname", "time", "user", "wd")

ROOT_INDEX = (
    f"Open Agent File System (OAFS v{OAFS_VERSION}, Plan 9) —"
    ' read open("/srv/oafs").read() for manifest\n'
    "/fs/     workspace directory listings inside cwd (open('/fs/').read())\n"
    "/dev/    Plan 9 cons(3) devices: null (rw), time, random, pid, user, sysname, wd, osversion\n"
    "/env/    Plan 9 env(3) read-only secret-scrubbed session environment (open('/env/<NAME>'))\n"
    "/cmd/    async commands: open('/cmd', 'r+'), write(cmd), read() -> /cmd/<id>;"
    " then read <job>/wait, <job>/status, <job>/output, or write 'kill' to <job>/ctl\n"
    "/proc/   Plan 9 proc(3) session processes: /proc/<pid>/"
    "{status,args,cwd,fd,output,wait,ctl,note,notepg}\n"
    "/net/    Plan 9 ip(3)/ndb(8) networking (tcp, udp, tls, cs, dns): clone, ctl, data, listen,"
    " local, remote, status\n"
    "/srv/    Plan 9 srv(3) service registry (/srv/oafs manifest, mcp/*, ext/*, vfs/*, peer/*)\n"
    "/mnt/    Plan 9 mounted services: /mnt/mcp/, /mnt/skills/, /mnt/inbox/,"
    " /mnt/ext/, /mnt/<custom>/\n"
    "/doc/    bundled Markdown docs including OAFS spec (open('/doc/oafs').read())\n"
    "/tmp/    ephemeral per-call scratch directory\n"
)

CMD_HELP = (
    'submit: with open("/cmd", "r+") as f: f.write("pytest -q"); job = f.read().strip()\n'
    'await:  open(job + "/wait").read()\n'
    'check:  open(job + "/status").read()  |  open(job + "/output").read()\n'
    'cancel: with open(job + "/ctl", "w") as f: f.write("kill")\n'
)

PROC_HELP = (
    'inspect: open("/proc/<pid>/status").read()  |  args, cwd, fd, output, wait, note\n'
    'ctl:     open("/proc/<pid>/ctl", "w").write('
    '"stop"|"start"|"waitstop"|"kill"|"killgrp"|"interrupt"|"terminate"|"hangup")\n'
    'notes:   open("/proc/<pid>/note", "w").write("interrupt"|"terminate"|"stop"|"cont"|"kill")'
    "  |  notepg\n"
)
_PROC_FILES = ("args", "ctl", "cwd", "fd", "note", "notepg", "output", "status", "wait")

NET_HELP = (
    'dial:   cid = open("/net/tcp/clone").read().strip(); '
    'open(f"/net/tcp/{cid}/ctl", "w").write("connect host!port")\n'
    'io:     open(f"/net/tcp/{cid}/data", "w").write(req); '
    'resp = open(f"/net/tcp/{cid}/data").read()\n'
    'listen: open(f"/net/tcp/{cid}/ctl", "w").write("announce 127.0.0.1!0"); '
    'sid = open(f"/net/tcp/{cid}/listen").read().strip()\n'
    'lookup: open("/net/cs", "r+") (write "tcp!host!port")  |  /net/dns (write "host")\n'
    "protos: tcp/, udp/, tls/, cs, dns\n"
)
_NET_CONN_FILES = ("ctl", "data", "listen", "local", "remote", "status")

INBOX_HELP = (
    'read:      open("/mnt/inbox/unread").read()  |  open("/mnt/inbox/<id>").read()\n'
    'wait:      open("/mnt/inbox/wait").read()  (or r+ write("10") for custom timeout_s)\n'
    'ack:       open("/mnt/inbox/<id>/ack", "w").write("ok")  |  /mnt/inbox/ack\n'
    'peers:     open("/mnt/inbox/peers").read()\n'
    'steer:     open("/mnt/inbox", "w").write(repr({"to": "<run_id>", "body": "..."}))\n'
    'subscribe: open("/mnt/inbox/subscribe", "w").write(repr({"server": "<name>"}))\n'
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


def find_docs_root() -> Path | None:
    """Locate Rio's bundled Markdown documentation directory (repo checkout or wheel)."""
    pkg_dir = Path(__file__).resolve().parent
    repo_docs = pkg_dir.parent.parent / "docs"
    if (repo_docs / "oafs.md").is_file():
        return repo_docs.resolve()
    bundled = pkg_dir / "_docs"
    if bundled.is_dir():
        return bundled.resolve()
    return None


def _doc_title(path: Path) -> str:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("# "):
                return stripped[2:].strip()
    except OSError:
        pass
    return path.stem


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
        docs_root: Path | None = None,
        net_manager: NetManager | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.mcp_client = mcp_client
        self.cmd_manager = cmd_manager
        self.net_manager = net_manager if net_manager is not None else NetManager()
        self.skills = skills if skills is not None else SkillCatalog(self.cwd)
        self.inbox = inbox
        self.extensions = extensions
        self.ext_ctx = ext_ctx
        self.docs_root = docs_root.resolve() if docs_root is not None else find_docs_root()

    def _root_index(self) -> str:
        return ROOT_INDEX

    def _read_mnt_index(self) -> str:
        lines = [
            "/mnt/mcp/     external MCP servers (/mnt/mcp/<server>/<tool>; r+ write(repr(args)),"
            " eval(read()) to call)\n",
            "/mnt/skills/  Agent Skills (/mnt/skills/<source>/<path>)\n",
            "/mnt/inbox/   steering & live MCP events (unread, wait, peers, <id>/ack, subscribe)\n",
        ]
        if self.extensions is not None:
            if self.extensions.codemode_tools():
                lines.append(
                    "/mnt/ext/     extension tools (read /mnt/ext/, /mnt/ext/<tool>; "
                    "open(..., 'r+'), write(repr(args)), eval(read()) to call)\n"
                )
            for mount in self.extensions.vfs_mounts():
                pad = max(1, 13 - len(mount.namespace) - 6)
                lines.append(f"/mnt/{mount.namespace}/{' ' * pad}{mount.description}\n")
        return "".join(lines)

    def read(self, path: str, scope: CallScope | None = None) -> str:
        """Handle read-only ``open('/...', 'r').read()`` for Plan 9 OAFS v1.

        Blocking reads (``wait``, ``listen``, ``data``) end at ``scope``'s deadline or cancel.
        """
        parts, trailing_slash = _split_oafs_path(path)
        if not parts:
            return self._root_index()
        namespace, rest = parts[0], parts[1:]
        if namespace == "fs":
            return self._read_fs(rest)
        if namespace == "dev":
            return self._read_dev(rest)
        if namespace == "env":
            return self._read_env(rest)
        if namespace == "cmd":
            return self._read_cmd(rest, scope)
        if namespace == "proc":
            return self._read_proc(rest, scope)
        if namespace == "net":
            return self._read_net(rest, scope)
        if namespace == "srv":
            return self._read_srv(rest)
        if namespace == "doc":
            return self._read_docs(rest)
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
        if parts == ["cmd"] or (parts == ["cmd", "new"] and not trailing_slash):
            command, timeout_s = parse_cmd_request(payload)
            return self.cmd_manager.submit(command, timeout_s) + "\n"
        if parts and not trailing_slash:
            namespace, rest = parts[0], parts[1:]
            if namespace == "dev" and rest == ["null"]:
                return ""
            if namespace == "cmd":
                return self._write_cmd(rest, payload, path)
            if namespace == "proc":
                return self._write_proc(rest, payload, path, scope)
            if namespace == "net":
                return self._write_net(rest, payload, path)
            if namespace == "mnt" and rest:
                mount, sub = rest[0], rest[1:]
                if mount == "mcp":
                    return self._write_mcp(sub, payload, path, scope)
                if mount == "inbox":
                    return self._write_inbox(sub, payload, scope)
                if mount == "ext" and len(sub) == 1:
                    return self._write_ext(sub[0], payload)
                if self.extensions is not None and self.ext_ctx is not None:
                    provider = self.extensions.get_vfs(mount)
                    if provider is not None:
                        if provider.write is None:
                            raise PermissionError(f"Virtual path is read-only: {path}")
                        return provider.write(sub, payload, self.ext_ctx)
        raise PermissionError(
            "Virtual path is read-only (writable: /dev/null, /cmd, /cmd/<id>/ctl, "
            "/proc/<pid>/{ctl,note,notepg}, /net/{cs,dns,<proto>/clone,"
            "<proto>/<id>/{ctl,data}}, /mnt/mcp/<server>/<tool>, /mnt/inbox*, "
            f"/mnt/ext/<tool>): {path}"
        )

    def _read_dev(self, rest: list[str]) -> str:
        if not rest:
            return "\n".join(_DEV_FILES) + "\n"
        if len(rest) == 1:
            name = rest[0]
            if name == "null":
                return ""
            if name == "time":
                ns = time.time_ns()
                sec = ns // 1_000_000_000
                ms = ns // 1_000_000
                iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                return f"{sec} {ms} {ns} {iso}\n"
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
                return f"{platform.system().lower()} {platform.machine().lower()}\n"
            if name == "wd":
                return f"{self.cwd}\n"
            if name == "osversion":
                return f"OAFS/{OAFS_VERSION} rio/{current_version()}\n"
        raise FileNotFoundError(f"No such device: /dev/{'/'.join(rest)}")

    def _read_env(self, rest: list[str]) -> str:
        safe = filter_env(os.environ, self.cmd_manager.env_policy)
        if not rest:
            names = sorted(safe)
            return "\n".join(names) + ("\n" if names else "")
        if len(rest) == 1 and rest[0] in safe:
            return safe[rest[0]]
        raise FileNotFoundError(f"No such environment variable: /env/{'/'.join(rest)}")

    def _oafs_manifest(self) -> dict[str, Any]:
        mounts = ["mcp", "skills", "inbox"]
        if self.extensions is not None:
            if self.extensions.codemode_tools():
                mounts.append("ext")
            mounts.extend(m.namespace for m in self.extensions.vfs_mounts())
        return {
            "protocol": "oafs",
            "version": OAFS_VERSION,
            "implementation": {"name": "rio", "version": current_version()},
            "root": "/",
            "profiles": ["core", "net", "mcp", "skills", "inbox", "doc", "extensions"],
            "namespaces": list(OAFS_ROOTS),
            "mounts": mounts,
            "limits": {
                "max_output_bytes": MAX_CMD_OUTPUT_BYTES,
                "max_net_conns": MAX_NET_CONNS,
                "max_net_read_bytes": MAX_NET_READ_BYTES,
                "max_net_write_bytes": MAX_NET_WRITE_BYTES,
            },
        }

    def _service_map(self) -> dict[str, str]:
        services: dict[str, str] = {"oafs": "/srv/oafs"}
        for name in sorted(self.mcp_client.servers):
            services[f"mcp/{name}"] = f"/mnt/mcp/{name}/"
        if self.extensions is not None:
            for tool in self.extensions.codemode_tools():
                services[f"ext/{tool.name}"] = f"/mnt/ext/{tool.name}"
            for mount in self.extensions.vfs_mounts():
                services[f"vfs/{mount.namespace}"] = f"/mnt/{mount.namespace}/"
        if self.inbox is not None:
            for peer in self.inbox.peers():
                services[f"peer/{peer.run_id}"] = "/mnt/inbox"
        return services

    def _read_srv(self, rest: list[str]) -> str:
        services = self._service_map()
        if not rest:
            return "\n".join(sorted(services)) + "\n"
        if rest == ["oafs"]:
            return json.dumps(self._oafs_manifest(), indent=2) + "\n"
        key = "/".join(rest)
        if key in services:
            return f"service: {key}\nmount: {services[key]}\n"
        raise FileNotFoundError(f"No such service: /srv/{key}")

    def _write_cmd(self, rest: list[str], payload: str, path: str) -> str:
        if len(rest) == 2 and rest[1] == "ctl":
            action = payload.strip().lower()
            if action not in ("kill", "cancel"):
                raise ValueError(f"Unknown ctl action {payload!r}; expected 'kill' or 'cancel'")
            return self.cmd_manager.cancel(rest[0])
        raise PermissionError(f"Command path is read-only: {path}")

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
        raise PermissionError(f"MCP path is read-only: {path}")

    def _parse_pid(self, raw: str) -> int:
        if not raw.isascii() or not raw.isdigit():
            raise FileNotFoundError(f"No such process: /proc/{raw}")
        pid = int(raw)
        if pid <= 0:
            raise FileNotFoundError(f"No such process: /proc/{raw}")
        return pid

    def _read_proc(self, rest: list[str], scope: CallScope | None = None) -> str:
        if not rest:
            procs = self.cmd_manager.proc_list()
            if not procs:
                return PROC_HELP + "(no processes)\n"
            rows = [
                f"{info.pid}\t{PLAN9_STATES[info.status]}\t{info.job_id}\t{info.command}"
                for info, _ in procs
            ]
            return PROC_HELP + "\n".join(rows) + "\n"
        pid = self._parse_pid(rest[0])
        if len(rest) == 1:
            self.cmd_manager.proc_status(pid)  # verify process exists
            return "\n".join(_PROC_FILES) + "\n"
        if len(rest) == 2:
            sub = rest[1]
            if sub == "status":
                return self.cmd_manager.proc_status(pid)
            if sub == "args":
                return self.cmd_manager.proc_args(pid)
            if sub == "cwd":
                return self.cmd_manager.proc_cwd(pid)
            if sub == "fd":
                return self.cmd_manager.proc_fd(pid)
            if sub == "output":
                return self.cmd_manager.proc_output(pid)
            if sub == "wait":
                return self.cmd_manager.proc_wait(pid, scope)
            if sub == "note":
                return self.cmd_manager.proc_notes(pid)
            if sub in ("ctl", "notepg"):
                raise PermissionError(f"Virtual file is write-only: /proc/{pid}/{sub}")
        raise FileNotFoundError(f"No such proc path: /proc/{'/'.join(rest)}")

    def _write_proc(
        self, rest: list[str], payload: str, path: str, scope: CallScope | None = None
    ) -> str:
        if len(rest) == 2:
            pid = self._parse_pid(rest[0])
            sub = rest[1]
            if sub == "ctl":
                return self.cmd_manager.proc_ctl(pid, payload, scope)
            if sub == "note":
                return self.cmd_manager.proc_note(pid, payload, group=False)
            if sub == "notepg":
                return self.cmd_manager.proc_note(pid, payload, group=True)
        raise PermissionError(f"Proc path is read-only: {path}")

    def _parse_net_proto(self, raw: str) -> NetProto:
        proto = parse_proto(raw)
        if proto is not None:
            return proto
        raise FileNotFoundError(f"Unknown net protocol: /net/{raw}")

    def _read_net(self, rest: list[str], scope: CallScope | None = None) -> str:
        if not rest:
            rows: list[str] = []
            for proto in NET_PROTOS:
                for info in self.net_manager.list_proto(proto):
                    endpoints = " ".join(x for x in (info.local, info.remote) if x)
                    rows.append(f"{proto}/{info.conn_id}\t{info.state}\t{endpoints}")
            body = "\n".join(rows) + "\n" if rows else "(no active connections)\n"
            return NET_HELP + body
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

    def _write_net(self, rest: list[str], payload: str, path: str) -> str:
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
        raise PermissionError(f"Net path is read-only: {path}")

    def _iter_doc_files(self, base: Path) -> list[Path]:
        assert self.docs_root is not None
        found: list[Path] = []
        for path in sorted(base.rglob("*.md")):
            if path.is_symlink():
                continue
            resolved = path.resolve()
            try:
                resolved.relative_to(self.docs_root)
            except ValueError:
                continue
            if resolved.is_file():
                found.append(resolved)
        return found

    def _read_docs(self, rest: list[str]) -> str:
        if self.docs_root is None or not self.docs_root.is_dir():
            raise FileNotFoundError("Rio documentation is not installed")
        if not rest:
            files = self._iter_doc_files(self.docs_root)
            lines = [f"{p.relative_to(self.docs_root).as_posix()}\t{_doc_title(p)}" for p in files]
            header = 'read: open("/doc/<path>").read()  (shorthand: open("/doc/oafs").read())\n'
            return header + "\n".join(lines) + ("\n" if lines else "")
        candidate = self.docs_root.joinpath(*rest).resolve()
        try:
            candidate.relative_to(self.docs_root)
        except ValueError:
            raise PermissionError("Path escapes documentation root") from None
        if candidate.is_dir():
            files = self._iter_doc_files(candidate)
            lines = [f"{p.relative_to(candidate).as_posix()}\t{_doc_title(p)}" for p in files]
            return "\n".join(lines) + ("\n" if lines else "")
        if candidate.is_file() and candidate.suffix.lower() == ".md":
            return candidate.read_text(encoding="utf-8")
        if not candidate.suffix:
            with_md = candidate.with_suffix(".md").resolve()
            try:
                with_md.relative_to(self.docs_root)
            except ValueError:
                pass
            else:
                if with_md.is_file():
                    return with_md.read_text(encoding="utf-8")
        if len(rest) == 1:
            needle = rest[0].removesuffix(".md").lower()
            matches = [p for p in self._iter_doc_files(self.docs_root) if p.stem.lower() == needle]
            if len(matches) == 1:
                return matches[0].read_text(encoding="utf-8")
        raise FileNotFoundError(f"No such documentation path: /doc/{'/'.join(rest)}")

    def _read_ext(self, rest: list[str]) -> str:
        if self.extensions is None:
            return "(no extension tools registered)\n"
        tools = self.extensions.codemode_tools()
        if not rest:
            if not tools:
                return "(no extension tools registered)\n"
            lines = []
            for info in tools:
                first = info.description.splitlines()[0] if info.description else ""
                lines.append(f"{info.name}\t{first}" if first else info.name)
            return "\n".join(lines) + "\n"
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
            raise FileNotFoundError(f"Unknown extension tool: {name}")
        raise FileNotFoundError(f"No such extension path: /mnt/ext/{'/'.join(rest)}")

    def _write_ext(self, tool_name: str, payload: str) -> str:
        if self.extensions is None or self.ext_ctx is None:
            raise FileNotFoundError(f"Unknown extension tool: {tool_name}")
        args = parse_call_args(payload)
        try:
            result = self.extensions.execute_tool(tool_name, args, self.ext_ctx)
        except KeyError:
            raise FileNotFoundError(f"Unknown extension tool: {tool_name}") from None
        return repr(result)

    def _require_inbox(self) -> EventInbox:
        if self.inbox is None:
            raise OSError("Event inbox is not enabled for this runtime")
        return self.inbox

    def _read_inbox(self, rest: list[str], scope: CallScope | None = None) -> str:
        inbox = self._require_inbox()
        if not rest:
            events = inbox.list_events()
            if not events:
                return INBOX_HELP + "(no inbox events)\n"
            return INBOX_HELP + "\n".join(e.summary_line() for e in events) + "\n"
        if rest == ["unread"]:
            events = inbox.list_events(unacked_only=True)
            if not events:
                return "(no unread events)\n"
            return "\n".join(e.summary_line() for e in events) + "\n"
        if rest == ["peers"]:
            peers = inbox.peers()
            if not peers:
                return "(no active peers)\n"
            lines = []
            for p in peers:
                tag = " (self)" if p.run_id == inbox.run_id else ""
                lines.append(f"{p.run_id}{tag}\tpid={p.pid}\t{p.cwd}")
            return "\n".join(lines) + "\n"
        if rest == ["wait"]:
            arrived = self._inbox_wait(inbox, DEFAULT_WAIT_TIMEOUT_S, scope)
            if not arrived:
                return "(timeout: no new events)\n"
            return "\n".join(e.summary_line() for e in arrived) + "\n"
        if len(rest) == 1:
            event = inbox.get(rest[0])
            return (
                f"id: {event.id}\n"
                f"source: {event.source}\n"
                f"kind: {event.kind}\n"
                f"sender: {event.sender}\n"
                f"priority: {event.priority}\n"
                f"ts: {event.ts}\n"
                f"status: {event.status_label()}\n"
                f"body: {event.body}\n"
                f"data: {event.data!r}\n"
            )
        raise FileNotFoundError(f"No such inbox path: /mnt/inbox/{'/'.join(rest)}")

    def _inbox_wait(
        self, inbox: EventInbox, timeout_s: int, scope: CallScope | None
    ) -> list[EventRecord]:
        if scope is not None:
            timeout_s = min(timeout_s, int(scope.check("/mnt/inbox/wait")))
            if timeout_s < 1:
                return []
        return inbox.wait(timeout_s)

    def _write_inbox(self, rest: list[str], payload: str, scope: CallScope | None = None) -> str:
        inbox = self._require_inbox()
        if not rest or rest == ["send"]:
            args = parse_call_args(payload)
            target = args.get("to")
            if not isinstance(target, str) or not target.strip():
                raise ValueError("Inbox send requires a nonempty 'to' run_id")
            parsed = parse_steer_params(args, default_source="agent")
            sent_to = inbox.send_to_peer(
                target.strip(),
                parsed.body,
                kind=parsed.kind,
                priority=parsed.priority,
                data=parsed.data,
            )
            return f"sent to {sent_to}\n"
        if rest == ["wait"]:
            text = payload.strip()
            timeout_s = DEFAULT_WAIT_TIMEOUT_S
            if text:
                if text.isdigit():
                    timeout_s = int(text)
                else:
                    args = parse_call_args(text)
                    raw_timeout = args.get("timeout_s", DEFAULT_WAIT_TIMEOUT_S)
                    if not isinstance(raw_timeout, int) or isinstance(raw_timeout, bool):
                        raise ValueError("timeout_s must be an integer")
                    timeout_s = raw_timeout
            arrived = self._inbox_wait(inbox, timeout_s, scope)
            if not arrived:
                return "(timeout: no new events)\n"
            return "\n".join(e.summary_line() for e in arrived) + "\n"
        if rest == ["ack"]:
            count = inbox.ack_all()
            return f"acked {count}\n"
        if len(rest) == 2 and rest[1] == "ack":
            event = inbox.ack(rest[0])
            return f"acked {event.id}\n"
        if rest == ["subscribe"]:
            args = parse_call_args(payload)
            server = args.get("server")
            if not isinstance(server, str) or not server.strip():
                raise ValueError("subscribe requires a nonempty 'server' name")
            uri = args.get("uri")
            try:
                if isinstance(uri, str) and uri.strip():
                    self.mcp_client.subscribe(server.strip(), uri.strip())
                    return f"subscribed {server.strip()} {uri.strip()}\n"
                self.mcp_client.listen(server.strip())
                return f"subscribed {server.strip()}\n"
            except McpClientError as exc:
                raise OSError(str(exc)) from None
        if rest == ["unsubscribe"]:
            args = parse_call_args(payload)
            server = args.get("server")
            uri = args.get("uri")
            if not isinstance(server, str) or not server.strip():
                raise ValueError("unsubscribe requires a nonempty 'server' name")
            if not isinstance(uri, str) or not uri.strip():
                raise ValueError("unsubscribe requires a nonempty 'uri'")
            try:
                self.mcp_client.unsubscribe(server.strip(), uri.strip())
            except McpClientError as exc:
                raise OSError(str(exc)) from None
            return f"unsubscribed {server.strip()} {uri.strip()}\n"
        raise PermissionError(f"Inbox path is read-only: /mnt/inbox/{'/'.join(rest)}")

    def _read_cmd(self, rest: list[str], scope: CallScope | None = None) -> str:
        if not rest:
            jobs = self.cmd_manager.list_jobs()
            if not jobs:
                return CMD_HELP + "(no command jobs submitted)\n"
            rows = [f"{j.job_id}\t{j.status_line()}\t{j.command}" for j in jobs]
            return CMD_HELP + "\n".join(rows) + "\n"
        job_id = rest[0]
        if len(rest) == 1:
            return self.cmd_manager.summary(job_id)
        if len(rest) == 2:
            sub = rest[1]
            if sub == "status":
                return self.cmd_manager.status(job_id)
            if sub == "output":
                return self.cmd_manager.output(job_id)
            if sub == "wait":
                return self.cmd_manager.wait(job_id, scope)
        raise FileNotFoundError(f"No such command path: /cmd/{'/'.join(rest)}")

    def _read_fs(self, rest: list[str]) -> str:
        target = (self.cwd.joinpath(*rest)).resolve() if rest else self.cwd
        try:
            target.relative_to(self.cwd)
        except ValueError:
            raise PermissionError("Path escapes working directory") from None
        if not target.exists():
            raise FileNotFoundError(f"No such directory: /fs/{'/'.join(rest)}")
        if not target.is_dir():
            raise NotADirectoryError(
                f"Not a directory (use open({'/'.join(rest)!r}) directly to read files)"
            )
        entries: list[str] = []
        for child in sorted(
            target.iterdir(), key=lambda p: (not (not p.is_symlink() and p.is_dir()), p.name)
        ):
            if child.name in _IGNORED_FS:
                continue
            if child.is_symlink():
                try:
                    child.resolve().relative_to(self.cwd)
                except ValueError:
                    continue
                entries.append(child.name)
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
                        f"input_schema: {schema!r}\n"
                        f'call: with open("/mnt/mcp/{server}/{tool_name}", "r+") as f: '
                        "f.write(repr({...})); result = eval(f.read())\n"
                    )
            raise FileNotFoundError(f"Unknown MCP tool: {server}.{tool_name}")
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
            if not lines:
                return "(no skills available)\n"
            return "\n".join(lines) + "\n"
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
