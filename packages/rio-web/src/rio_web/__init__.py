"""rio-web: chat with Rio in a local web page.

``rio ext run web [PORT]`` serves http://127.0.0.1:PORT/ (default 8765) and
prints a link with a one-time token. The page lists sessions in a sidebar (those
that need attention first: failed, or running but quiet for 10 minutes), shows
each one as a chat that streams as the agent works, starts new runs in the
directory the command ran in, replies to finished ones (``resume``), steers
running ones, and stops the runs it started. Each turn it starts takes a
workspace snapshot, so the page can show the files the turn changed. It works
on a phone screen.

Only loopback is served. Every request needs the token (from the link, then an
``HttpOnly`` cookie) and the loopback ``Host`` (against DNS rebinding); every
change also needs the token in a header and this page's ``Origin``. Scripts run
only with a per-response nonce. The rules are ``rio_web.policy``, checked by
Tanny. For remote use, forward the port over SSH or a private network.
"""

from __future__ import annotations

import hmac
import http.server
import json
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import rio
from rio.agents import AGENT_SPECS
from rio.api import RunResult, runs_dir
from rio.extensions import ExtensionAPI, ExtensionContext, RunDefaults
from rio.inbox import list_active_runs
from rio.meter import read_meter
from rio.sessions import SESSION_EVENTS_FILE, SESSION_META_FILE, SessionRecord, list_sessions
from rio.snapshots import SnapshotError, SnapshotStore
from rio_web.chat import TURNS_FILE, conversation, log_turn, title
from rio_web.policy import in_workspace, may_post, route, serves

EXTENSION_API_VERSION = 1
__version__ = "0.1.0"
DEFAULT_PORT = 8765
QUIET_S = 600
SESSIONS_SHOWN = 200
MAX_BODY_BYTES = 64 * 1024
STREAM_TICK_S = 0.5
MAX_DIFF_BYTES = 1_000_000
STOPPED = (130, 143, -2, -15)  # SIGINT or SIGTERM: stopped by a person, not failed
COOKIE = "rio_web"
_LOOPBACK = ("127.0.0.1", "localhost")
_PAGE = files("rio_web").joinpath("app.html").read_text(encoding="utf-8")

Runner = Callable[..., RunResult]


@dataclass
class Row:
    """One session as the sidebar shows it."""

    record: SessionRecord
    running: bool
    quiet_s: float

    @property
    def state(self) -> str:
        if self.running:
            return "quiet" if self.quiet_s >= QUIET_S else "running"
        if self.record.returncode in STOPPED:
            return "stopped"
        if self.record.returncode not in (0, None):
            return "failed"
        return "done"

    def to_dict(self) -> dict[str, Any]:
        r = self.record
        return {
            "run_id": r.run_id,
            "title": title(r.run_dir, r.task) or "Untitled",
            "agent": r.agent,
            "model": r.model,
            "cwd": r.cwd,
            "started_at": r.started_at,
            "returncode": r.returncode,
            "state": self.state,
            "attention": self.state in ("quiet", "failed"),
            "meter": read_meter(r.run_dir),
        }


def _same_cwd(session_cwd: str, target: Path) -> bool:
    if not session_cwd:
        return False
    try:
        return Path(session_cwd).resolve() == target
    except OSError:
        return False


def rows(
    root: Path,
    now: float,
    claimed: set[str] | frozenset[str] = frozenset(),
    cwd: Path | None = None,
) -> list[Row]:
    """Sessions newest first, with those needing attention, then running ones, on top."""
    active = {run.run_id for run in list_active_runs(root)} | set(claimed)
    target = cwd.resolve() if cwd is not None else None
    out = []
    for record in list_sessions(root, limit=0):
        # a run dir with neither is no session: `rio mcp` scratch, or a run that never started
        meta, turns = record.run_dir / SESSION_META_FILE, record.run_dir / TURNS_FILE
        if not (meta.exists() or turns.exists() or record.run_id in claimed):
            continue
        if target is not None and not in_workspace(
            _same_cwd(record.cwd, target), record.run_id in claimed
        ):
            continue
        if len(out) == SESSIONS_SHOWN:
            break
        try:
            last = (record.run_dir / SESSION_EVENTS_FILE).stat().st_mtime
        except OSError:
            last = record.run_dir.stat().st_mtime if record.run_dir.exists() else now
        out.append(Row(record, record.run_id in active, max(0.0, now - last)))
    rank = {"quiet": 0, "failed": 1, "running": 2, "stopped": 3, "done": 3}
    return sorted(out, key=lambda r: rank[r.state])  # stable: newest first within a group


def changes(run_dir: Path) -> dict[str, Any]:
    """What the session's last snapshotted turn changed, as a unified diff: to the
    workspace now while the turn runs."""
    try:
        record = SessionRecord.from_dict(
            json.loads((run_dir / SESSION_META_FILE).read_text()), run_dir
        )
    except (OSError, ValueError, TypeError, AttributeError):
        record = SessionRecord(run_id=run_dir.name, run_dir=run_dir)
    if not record.snapshot_id or not record.cwd:
        return {"snapshot_id": None, "diff": "", "truncated": False}
    try:
        diff = SnapshotStore(Path(record.cwd)).diff(record.snapshot_id)
    except SnapshotError as exc:
        return {
            "snapshot_id": record.snapshot_id,
            "diff": "",
            "truncated": False,
            "error": str(exc),
        }
    cut = diff[:MAX_DIFF_BYTES]
    return {"snapshot_id": record.snapshot_id, "diff": cut, "truncated": len(cut) < len(diff)}


def _is_run_id(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 64 and value.isalnum()


class WebServer(http.server.ThreadingHTTPServer):
    """The page on loopback, with its own secret ``token``, and the turns it started."""

    daemon_threads = True

    def __init__(
        self,
        port: int = DEFAULT_PORT,
        root: Callable[[], Path] = runs_dir,
        cwd: Path | None = None,
        runner: Runner | None = None,
        defaults: RunDefaults | None = None,
    ) -> None:
        self.token = secrets.token_urlsafe(24)
        self.root = root
        self.cwd = (cwd or Path.cwd()).resolve()
        self.runner = runner if runner is not None else rio.run
        self.defaults = defaults if defaults is not None else RunDefaults()
        self.stopping = threading.Event()
        self._lock = threading.Lock()
        self._turns: dict[str, threading.Event] = {}  # run_id -> cancel, while a turn runs
        super().__init__(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
        self.port = int(self.socket.getsockname()[1])
        self.RequestHandlerClass = make_handler(self)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"

    def claimed(self) -> set[str]:
        with self._lock:
            return set(self._turns)

    def is_active(self, run_id: str) -> bool:
        return any(run.run_id == run_id for run in list_active_runs(self.root()))

    def session_in_scope(self, run_id: str) -> bool:
        """Whether ``run_id`` belongs to this server's workspace (or was started here)."""
        if in_workspace(False, run_id in self.claimed()):
            return True
        try:
            data = json.loads((self.root() / run_id / SESSION_META_FILE).read_text())
        except (OSError, ValueError):
            return False
        raw_cwd = data.get("cwd") if isinstance(data, dict) else None
        return in_workspace(isinstance(raw_cwd, str) and _same_cwd(raw_cwd, self.cwd), False)

    def send(self, run_id: str | None, text: str, agent: str, model: str | None) -> dict[str, Any]:
        """Start a new run, reply to a finished one, or steer a running one."""
        root = self.root()
        new = run_id is None
        if new:
            run_id = uuid.uuid4().hex
        elif not self.session_in_scope(run_id):
            raise FileNotFoundError("No such session")
        cancel = threading.Event()
        with self._lock:  # route and claim at once: two tabs cannot both start a turn
            where = route(self.is_active(run_id), run_id in self._turns)
            if where == "start":
                self._turns[run_id] = cancel
        if where == "busy":
            raise PermissionError("The agent is starting; send again in a moment")
        if where == "steer":
            if not rio.steer(run_id, text, sender="web", runs_root=root):
                raise PermissionError("The agent is not reading messages; send again in a moment")
            log_turn(root / run_id, "user", text)
            return {"run_id": run_id, "route": "steer"}
        log_turn(root / run_id, "user", text)
        threading.Thread(
            target=self._turn, args=(run_id, text, new, agent, model, cancel), daemon=True
        ).start()
        return {"run_id": run_id, "route": "start"}

    def _session_agent(self, run_id: str) -> str | None:
        try:
            data = json.loads((self.root() / run_id / SESSION_META_FILE).read_text())
        except (OSError, ValueError):
            return None
        agent = data.get("agent") if isinstance(data, dict) else None
        return agent if isinstance(agent, str) else None

    def _thinking_for(self, agent: str | None) -> str | None:
        thinking = self.defaults.thinking
        if not thinking:
            return None
        if agent is not None and agent in AGENT_SPECS:
            return thinking if thinking in AGENT_SPECS[agent].thinking_levels else None
        return thinking

    def _turn(
        self,
        run_id: str,
        text: str,
        new: bool,
        agent: str,
        model: str | None,
        cancel: threading.Event,
    ) -> None:
        root = self.root()
        extra: dict[str, Any] = {}
        if self.defaults.mcp_configs:
            extra["mcp_configs"] = self.defaults.mcp_configs
        if self.defaults.extensions:
            extra["extensions"] = self.defaults.extensions
        if self.defaults.extension_flags:
            extra["extension_flags"] = self.defaults.extension_flags
        if self.defaults.verify:
            extra["verify"] = self.defaults.verify
        target_agent = agent if new else self._session_agent(run_id)
        thinking = self._thinking_for(target_agent)
        if thinking is not None:
            extra["thinking"] = thinking
        try:
            if new:
                self.runner(
                    text,
                    agent=agent,
                    model=model,
                    cwd=self.cwd,
                    output_format="json",
                    snapshot=True,
                    run_id=run_id,
                    runs_root=root,
                    cancel=cancel,
                    **extra,
                )
            else:
                self.runner(
                    text,
                    resume=run_id,
                    output_format="json",
                    snapshot=True,
                    runs_root=root,
                    cancel=cancel,
                    **extra,
                )
        except Exception as exc:  # show every failure in the chat
            log_turn(root / run_id, "error", f"rio-web: {exc}")
        finally:
            with self._lock:
                self._turns.pop(run_id, None)

    def stop(self, run_id: str) -> None:
        with self._lock:
            cancel = self._turns.get(run_id)
        if cancel is None:
            raise PermissionError("Only runs started from this page can be stopped here")
        cancel.set()


def make_handler(server: WebServer) -> type[http.server.BaseHTTPRequestHandler]:
    token = server.token
    hosts = {f"{h}:{server.port}" for h in _LOOPBACK}
    origins = {f"http://{h}" for h in hosts}

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "rio-web"

        def log_message(self, format: str, *args: Any) -> None:
            return  # keep the terminal quiet; nothing secret should reach logs

        def _headers(self, code: int, ctype: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for key, value in (extra or {}).items():
                self.send_header(key, value)

        def _send(
            self, code: int, body: str, ctype: str, extra: dict[str, str] | None = None
        ) -> None:
            data = body.encode()
            self._headers(code, ctype, extra)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code: int, payload: dict[str, Any]) -> None:
            self._send(code, json.dumps(payload), "application/json")

        def _host_ok(self) -> bool:
            return self.headers.get("Host", "") in hosts

        def _cookie_ok(self) -> bool:
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE and hmac.compare_digest(value.encode(), token.encode()):
                    return True
            return False

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            given = next(
                (v for k, _, v in (p.partition("=") for p in url.query.split("&")) if k == "t"),
                "",
            )
            if given and serves(
                self._host_ok(), hmac.compare_digest(given.encode(), token.encode())
            ):
                # trade the token in the URL for a cookie, then drop it from the URL
                cookie = f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"
                self._send(303, "", "text/plain", {"Location": "/", "Set-Cookie": cookie})
                return
            if not serves(self._host_ok(), self._cookie_ok()):
                self._send(403, "Open the link that `rio ext run web` printed.\n", "text/plain")
                return
            parts = url.path.strip("/").split("/")
            if url.path == "/":
                nonce = secrets.token_urlsafe(16)
                csp = (
                    f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
                    "form-action 'none'; frame-ancestors 'none'"
                )
                page = _PAGE.replace("{{NONCE}}", nonce).replace("{{TOKEN}}", token)
                self._send(200, page, "text/html; charset=utf-8", {"Content-Security-Policy": csp})
            elif parts == ["api", "sessions"]:
                claimed = server.claimed()
                default_agent = (
                    server.defaults.agent if server.defaults.agent in AGENT_SPECS else "claude"
                )
                self._json(
                    200,
                    {
                        "sessions": [
                            r.to_dict()
                            for r in rows(server.root(), time.time(), claimed, cwd=server.cwd)
                        ],
                        "cwd": str(server.cwd),
                        "agents": [default_agent, *sorted(set(AGENT_SPECS) - {default_agent})],
                        "default_agent": default_agent,
                        "default_model": server.defaults.model,
                    },
                )
            elif len(parts) == 4 and parts[:2] == ["api", "s"] and parts[3] == "stream":
                # the run dir, not run.json: a new chat's stream opens before rio.run writes it
                if (
                    _is_run_id(parts[2])
                    and (server.root() / parts[2]).is_dir()
                    and server.session_in_scope(parts[2])
                ):
                    self._stream(parts[2])
                else:
                    self._json(404, {"error": "No such session"})
            elif len(parts) == 4 and parts[:2] == ["api", "s"] and parts[3] == "diff":
                if (
                    _is_run_id(parts[2])
                    and (server.root() / parts[2]).is_dir()
                    and server.session_in_scope(parts[2])
                ):
                    self._json(200, changes(server.root() / parts[2]))
                else:
                    self._json(404, {"error": "No such session"})
            else:
                self._json(404, {"error": "Not found"})

        def _stream(self, run_id: str) -> None:
            """Server-sent events: the chat so far, then whatever the agent adds."""
            run_dir = server.root() / run_id
            self._headers(200, "text/event-stream")
            self.end_headers()
            events = turns = 0
            last_running: bool | None = None
            last_meter: dict[str, Any] | None = None
            beat = time.monotonic()
            while not server.stopping.is_set():
                if not run_dir.is_dir():  # run.json alone blinks out as a run closes
                    self.wfile.write(b"event: gone\ndata: {}\n\n")
                    return
                new, events, turns = conversation(run_dir, events, turns)
                ours = run_id in server.claimed()
                running = ours or server.is_active(run_id)
                meter = read_meter(run_dir)
                try:
                    if new or running != last_running or meter != last_meter:
                        payload = {
                            "items": new,
                            "running": running,
                            "ours": ours,
                            "meter": meter,
                        }
                        self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
                        self.wfile.flush()
                        last_running = running
                        last_meter = meter
                        beat = time.monotonic()
                    elif time.monotonic() - beat > 15:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        beat = time.monotonic()
                except OSError:
                    return  # the tab closed
                server.stopping.wait(STREAM_TICK_S)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            allowed = may_post(
                self._host_ok(),
                self._cookie_ok(),
                hmac.compare_digest(self.headers.get("X-Rio-Token", "").encode(), token.encode()),
                self.headers.get("Origin") in origins,
            )
            if not allowed or length > MAX_BODY_BYTES:
                self._json(403, {"error": "Forbidden"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": "Expected a JSON object"})
                return
            run_id = body.get("run_id")
            if run_id is not None and not _is_run_id(run_id):
                self._json(400, {"error": "Bad run_id"})
                return
            path = urlsplit(self.path).path
            try:
                if path == "/api/send":
                    text = body.get("text")
                    agent = body.get("agent") or server.defaults.agent
                    model = body.get("model") or None
                    if not isinstance(text, str) or not text.strip():
                        raise ValueError("Write a message first")
                    if agent not in AGENT_SPECS or not isinstance(model, str | None):
                        raise ValueError("Unknown agent or model")
                    self._json(200, server.send(run_id, text.strip(), agent, model))
                elif path == "/api/stop" and run_id is not None:
                    server.stop(run_id)
                    self._json(200, {"stopping": True})
                else:
                    self._json(404, {"error": "Not found"})
            except FileNotFoundError as exc:
                self._json(404, {"error": str(exc)})
            except (PermissionError, ValueError) as exc:
                self._json(409, {"error": str(exc)})

    return Handler


def web(argv: list[str], ctx: ExtensionContext) -> int:
    """``rio ext run [RUN_OPTS] web [PORT]``."""
    port = DEFAULT_PORT
    if len(argv) == 1 and argv[0].isdigit():
        port = int(argv[0])
    elif argv:
        print(
            "usage: rio ext run [--cwd DIR] [--mcp-config PATH] [-a AGENT] [-m MODEL] "
            "[-t LEVEL] [--verify CMD] web [PORT]"
        )
        return 2
    server = WebServer(port, cwd=ctx.cwd, defaults=ctx.run_defaults)
    print(f"Rio: {server.url}", flush=True)
    print(f"New chats run in {server.cwd}. Ctrl-C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stopping.set()
        server.server_close()
    return 0


def setup(rio_api: ExtensionAPI) -> None:
    rio_api.register_command("web", web, description="Chat with Rio in a local web page")
