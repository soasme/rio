"""Plan-9-style virtual filesystem under ``/rio/`` for Small Python's ``open()``.

Provides progressive disclosure, asynchronous command requests, and MCP RPC
using only Python's builtin ``open()`` — zero custom globals in Small Python:

- ``/rio/`` — index of virtual namespaces (``fs/``, ``cmd/``, ``mcp/``, ``skills/``)
- ``/rio/fs/[dir]`` — list files and subdirectories inside ``cwd``
- ``/rio/cmd/`` (read) — usage and list of submitted async command jobs
- ``/rio/cmd`` (r+/w) — write a shell command (or dict with ``timeout_s``) to
  submit an async job; returns ``/rio/cmd/<id>`` immediately
- ``/rio/cmd/<id>/{status,output,wait,ctl}`` — inspect, stream, await, or
  cancel (write ``kill`` to ``ctl``) a command job
- ``/rio/mcp/`` — list configured external MCP server names
- ``/rio/mcp/<server>/`` — list tool names and summaries on ``<server>``
- ``/rio/mcp/<server>/<tool>`` (read / r+) — inspect schema or invoke tool
- ``/rio/skills/`` — list local and remote ``ext-skills`` entries
- ``/rio/skills/<source>/<path>`` — read skill file (SHA-256 verified for remote)
- ``/rio/inbox/`` — live steering and MCP server event inbox (``unread``, ``peers``,
  ``wait``, ``<id>``, ``<id>/ack``, ``subscribe``, write to ``/rio/inbox`` to steer a peer)
- ``/rio/docs/`` — built-in Rio Markdown documentation (read-only progressive disclosure)
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rio.cmd import PLAN9_STATES, CmdManager, parse_cmd_request
from rio.inbox import (
    DEFAULT_WAIT_TIMEOUT_S,
    EventInbox,
    parse_steer_params,
)
from rio.mcp_client import McpClient, McpClientError
from rio.mcp_skills import SkillCatalog
from rio.net import NET_PROTOS, NetManager, NetProto, parse_proto

if TYPE_CHECKING:
    from rio.extensions.runtime import ExtensionRuntime
    from rio.extensions.types import ExtensionContext

_IGNORED_FS = frozenset({".git", "__pycache__"})

ROOT_INDEX = (
    "/rio/fs/      list directory entries inside cwd (e.g. open('/rio/fs/').read())\n"
    "/rio/cmd/     async command requests: open('/rio/cmd', 'r+'), write(cmd), read() -> job path;"
    " then read <job>/wait, <job>/status, <job>/output, or write 'kill' to <job>/ctl\n"
    "/rio/proc/    Plan 9 process interface for session jobs: read /rio/proc/, /rio/proc/<pid>/,"
    " status, args, cwd, fd, output, wait, note; write ctl, note, or notepg\n"
    "/rio/net/     Plan 9 networking (tcp, udp, tls, cs, dns): open('/rio/net/tcp/clone').read(),"
    " write 'connect host!port' to ctl, write/read data, 'hangup' to close\n"
    "/rio/mcp/     configured MCP servers (read /rio/mcp/<server>/, /rio/mcp/<server>/<tool>;"
    " open(..., 'r+'), write(repr(args)), eval(read()) to call)\n"
    "/rio/skills/  available Agent Skills (read /rio/skills/<source>/<path>)\n"
    "/rio/inbox/   human/peer steering & live MCP events (read /rio/inbox/, /rio/inbox/unread,"
    " /rio/inbox/wait, /rio/inbox/peers; ack via /rio/inbox/<id>/ack; write to /rio/inbox to"
    " steer a peer or /rio/inbox/subscribe to listen to an MCP server)\n"
    "/rio/docs/    Rio runtime, VFS, CLI, config, and Extension API docs"
    " (open('/rio/docs/').read(), open('/rio/docs/<topic>').read())\n"
)

CMD_HELP = (
    'submit: with open("/rio/cmd", "r+") as f: f.write("pytest -q"); job = f.read().strip()\n'
    'await:  open(job + "/wait").read()\n'
    'check:  open(job + "/status").read()  |  open(job + "/output").read()\n'
    'cancel: with open(job + "/ctl", "w") as f: f.write("kill")\n'
)

PROC_HELP = (
    'inspect: open("/rio/proc/<pid>/status").read()  |  args, cwd, fd, output, wait, note\n'
    'ctl:     open("/rio/proc/<pid>/ctl", "w").write('
    '"stop"|"start"|"waitstop"|"kill"|"killgrp"|"interrupt"|"terminate"|"hangup")\n'
    'notes:   open("/rio/proc/<pid>/note", "w").write("interrupt"|"terminate"|"stop"|"cont"|"kill")'
    "  |  notepg\n"
)
_PROC_FILES = ("args", "ctl", "cwd", "fd", "note", "notepg", "output", "status", "wait")

NET_HELP = (
    'dial:   cid = open("/rio/net/tcp/clone").read().strip(); '
    'open(f"/rio/net/tcp/{cid}/ctl", "w").write("connect host!port")\n'
    'io:     open(f"/rio/net/tcp/{cid}/data", "w").write(req); '
    'resp = open(f"/rio/net/tcp/{cid}/data").read()\n'
    'listen: open(f"/rio/net/tcp/{cid}/ctl", "w").write("announce 127.0.0.1!0"); '
    'sid = open(f"/rio/net/tcp/{cid}/listen").read().strip()\n'
    'lookup: open("/rio/net/cs", "r+") (write "tcp!host!port")  |  /rio/net/dns (write "host")\n'
    "protos: tcp/, udp/, tls/, cs, dns\n"
)
_NET_CONN_FILES = ("ctl", "data", "listen", "local", "remote", "status")

INBOX_HELP = (
    'read:      open("/rio/inbox/unread").read()  |  open("/rio/inbox/<id>").read()\n'
    'wait:      open("/rio/inbox/wait").read()  (or r+ write("10") for custom timeout_s)\n'
    'ack:       open("/rio/inbox/<id>/ack", "w").write("ok")  |  /rio/inbox/ack\n'
    'peers:     open("/rio/inbox/peers").read()\n'
    'steer:     open("/rio/inbox", "w").write(repr({"to": "<run_id>", "body": "..."}))\n'
    'subscribe: open("/rio/inbox/subscribe", "w").write(repr({"server": "<name>"}))\n'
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


def find_docs_root() -> Path | None:
    """Locate Rio's bundled Markdown documentation directory (repo checkout or wheel)."""
    pkg_dir = Path(__file__).resolve().parent
    repo_docs = pkg_dir.parent.parent / "docs"
    if (repo_docs / "protocols" / "codemode.md").is_file():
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
    """Host backing store for ``open('/rio/...')`` inside Small Python."""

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
        text = ROOT_INDEX
        if self.extensions is not None:
            extras: list[str] = []
            if self.extensions.codemode_tools():
                extras.append(
                    "/rio/ext/     extension tools (read /rio/ext/, /rio/ext/<tool>; "
                    "open(..., 'r+'), write(repr(args)), eval(read()) to call)\n"
                )
            for mount in self.extensions.vfs_mounts():
                pad = max(1, 13 - len(mount.namespace) - 6)
                extras.append(f"/rio/{mount.namespace}/{' ' * pad}{mount.description}\n")
            if extras:
                text += "".join(extras)
        return text

    def read(self, path: str) -> str:
        """Handle read-only ``open('/rio/...', 'r').read()`` for progressive disclosure."""
        parts, trailing_slash = _split_rio_path(path)
        if not parts:
            return self._root_index()
        namespace, rest = parts[0], parts[1:]
        if namespace == "fs":
            return self._read_fs(rest)
        if namespace == "cmd":
            return self._read_cmd(rest)
        if namespace == "proc":
            return self._read_proc(rest)
        if namespace == "net":
            return self._read_net(rest)
        if namespace == "mcp":
            return self._read_mcp(rest)
        if namespace == "skills":
            return self._read_skills(rest, trailing_slash=trailing_slash)
        if namespace == "inbox":
            return self._read_inbox(rest)
        if namespace == "docs":
            return self._read_docs(rest)
        if namespace == "ext":
            return self._read_ext(rest)
        if self.extensions is not None and self.ext_ctx is not None:
            provider = self.extensions.get_vfs(namespace)
            if provider is not None:
                return provider.read(rest, trailing_slash, self.ext_ctx)
        raise FileNotFoundError(f"No such virtual path: {path}")

    def exec_write(self, path: str, payload: str) -> str:
        """Handle writes to writable ``/rio/`` command, proc, MCP, inbox, and ext endpoints."""
        parts, trailing_slash = _split_rio_path(path)
        if parts == ["cmd"] or (parts == ["cmd", "new"] and not trailing_slash):
            command, timeout_s = parse_cmd_request(payload)
            return self.cmd_manager.submit(command, timeout_s) + "\n"
        if parts and not trailing_slash:
            namespace, rest = parts[0], parts[1:]
            if namespace == "cmd":
                return self._write_cmd(rest, payload, path)
            if namespace == "proc":
                return self._write_proc(rest, payload, path)
            if namespace == "net":
                return self._write_net(rest, payload, path)
            if namespace == "mcp":
                return self._write_mcp(rest, payload, path)
            if namespace == "inbox":
                return self._write_inbox(rest, payload)
            if namespace == "ext" and len(rest) == 1:
                return self._write_ext(rest[0], payload)
            if self.extensions is not None and self.ext_ctx is not None:
                provider = self.extensions.get_vfs(namespace)
                if provider is not None:
                    if provider.write is None:
                        raise PermissionError(f"Virtual path is read-only: {path}")
                    return provider.write(rest, payload, self.ext_ctx)
        raise PermissionError(
            "Virtual path is read-only (writable: /rio/cmd, /rio/cmd/<id>/ctl, "
            "/rio/proc/<pid>/{ctl,note,notepg}, /rio/net/{cs,dns,<proto>/clone,"
            "<proto>/<id>/{ctl,data}}, /rio/mcp/<server>/<tool>, /rio/inbox*, "
            f"/rio/ext/<tool>): {path}"
        )

    def _write_cmd(self, rest: list[str], payload: str, path: str) -> str:
        if len(rest) == 2 and rest[1] == "ctl":
            action = payload.strip().lower()
            if action not in ("kill", "cancel"):
                raise ValueError(f"Unknown ctl action {payload!r}; expected 'kill' or 'cancel'")
            return self.cmd_manager.cancel(rest[0])
        raise PermissionError(f"Command path is read-only: {path}")

    def _write_mcp(self, rest: list[str], payload: str, path: str) -> str:
        if len(rest) == 2:
            server, tool = rest
            args = parse_call_args(payload)
            try:
                result = self.mcp_client.call_server_tool(server, tool, args)
            except McpClientError as exc:
                raise OSError(str(exc)) from None
            return repr(result)
        raise PermissionError(f"MCP path is read-only: {path}")

    def _parse_pid(self, raw: str) -> int:
        if not raw.isascii() or not raw.isdigit():
            raise FileNotFoundError(f"No such process: /rio/proc/{raw}")
        pid = int(raw)
        if pid <= 0:
            raise FileNotFoundError(f"No such process: /rio/proc/{raw}")
        return pid

    def _read_proc(self, rest: list[str]) -> str:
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
                return self.cmd_manager.proc_wait(pid)
            if sub == "note":
                return self.cmd_manager.proc_notes(pid)
            if sub in ("ctl", "notepg"):
                raise PermissionError(f"Virtual file is write-only: /rio/proc/{pid}/{sub}")
        raise FileNotFoundError(f"No such proc path: /rio/proc/{'/'.join(rest)}")

    def _write_proc(self, rest: list[str], payload: str, path: str) -> str:
        if len(rest) == 2:
            pid = self._parse_pid(rest[0])
            sub = rest[1]
            if sub == "ctl":
                return self.cmd_manager.proc_ctl(pid, payload)
            if sub == "note":
                return self.cmd_manager.proc_note(pid, payload, group=False)
            if sub == "notepg":
                return self.cmd_manager.proc_note(pid, payload, group=True)
        raise PermissionError(f"Proc path is read-only: {path}")

    def _parse_net_proto(self, raw: str) -> NetProto:
        proto = parse_proto(raw)
        if proto is not None:
            return proto
        raise FileNotFoundError(f"Unknown net protocol: /rio/net/{raw}")

    def _read_net(self, rest: list[str]) -> str:
        if not rest:
            rows: list[str] = []
            for proto in NET_PROTOS:
                for info in self.net_manager.list_proto(proto):
                    endpoints = " ".join(x for x in (info.local, info.remote) if x)
                    rows.append(f"{proto}/{info.conn_id}\t{info.state}\t{endpoints}")
            body = "\n".join(rows) + "\n" if rows else "(no active connections)\n"
            return NET_HELP + body
        if rest in (["cs"], ["dns"]):
            raise PermissionError(
                f"Write a query to /rio/net/{rest[0]} in 'r+' mode before reading"
            )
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
                return self.net_manager.read_data(proto, conn_id)
            if sub == "listen":
                return self.net_manager.listen(proto, conn_id)
            if sub == "ctl":
                raise PermissionError(f"Virtual file is write-only: /rio/net/{proto}/{conn_id}/ctl")
        raise FileNotFoundError(f"No such net path: /rio/net/{'/'.join(rest)}")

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
            header = (
                'read: open("/rio/docs/<path>").read()'
                '  (shorthand: open("/rio/docs/extensions").read())\n'
            )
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
        raise FileNotFoundError(f"No such documentation path: /rio/docs/{'/'.join(rest)}")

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
                        f'call: with open("/rio/ext/{info.name}", "r+") as f: '
                        "f.write(repr({...})); result = eval(f.read())\n"
                    )
            raise FileNotFoundError(f"Unknown extension tool: {name}")
        raise FileNotFoundError(f"No such extension path: /rio/ext/{'/'.join(rest)}")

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

    def _read_inbox(self, rest: list[str]) -> str:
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
            arrived = inbox.wait(DEFAULT_WAIT_TIMEOUT_S)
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
        raise FileNotFoundError(f"No such inbox path: /rio/inbox/{'/'.join(rest)}")

    def _write_inbox(self, rest: list[str], payload: str) -> str:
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
            arrived = inbox.wait(timeout_s)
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
        raise PermissionError(f"Inbox path is read-only: /rio/inbox/{'/'.join(rest)}")

    def _read_cmd(self, rest: list[str]) -> str:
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
                return self.cmd_manager.wait(job_id)
        raise FileNotFoundError(f"No such command path: /rio/cmd/{'/'.join(rest)}")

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
