"""rio-web: a local web page of Rio sessions, which need attention, and steering.

``rio ext run web [PORT]`` serves http://127.0.0.1:PORT/ (default 8765) and
prints a link with a one-time token. The page lists sessions (running first,
then those that need attention: failed, or running but quiet for 10 minutes),
shows each transcript, and sends steering messages to running sessions. It
works on a phone screen.

Only loopback is served, and every request needs the token (from the link, then
a cookie); the ``Host`` header must be the loopback address, against DNS
rebinding. For remote use, forward the port over SSH or a private network.
"""

from __future__ import annotations

import hmac
import html
import http.server
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import rio
from rio.api import runs_dir
from rio.extensions import ExtensionAPI, ExtensionContext
from rio.inbox import list_active_runs
from rio.sessions import (
    SESSION_EVENTS_FILE,
    SessionRecord,
    format_session_history,
    list_sessions,
    load_session_history,
)

EXTENSION_API_VERSION = 1
__version__ = "0.1.0"
DEFAULT_PORT = 8765
QUIET_S = 600
SESSIONS_SHOWN = 100
MAX_FORM_BYTES = 16 * 1024
COOKIE = "rio_web"
_LOOPBACK = ("127.0.0.1", "localhost")


@dataclass
class Row:
    """One session as the list shows it."""

    record: SessionRecord
    running: bool
    quiet_s: float

    @property
    def state(self) -> str:
        if self.running:
            return "quiet" if self.quiet_s >= QUIET_S else "running"
        if self.record.returncode not in (0, None):
            return "failed"
        return "done"

    @property
    def needs_attention(self) -> bool:
        return self.state in ("quiet", "failed")


def rows(root: Path, now: float) -> list[Row]:
    """Sessions newest first, with running ones and those needing attention on top."""
    active = {run.run_id for run in list_active_runs(root)}
    out = []
    for record in list_sessions(root, limit=SESSIONS_SHOWN):
        events = record.run_dir / SESSION_EVENTS_FILE
        try:
            last = events.stat().st_mtime
        except OSError:
            last = record.run_dir.stat().st_mtime if record.run_dir.exists() else now
        out.append(Row(record, record.run_id in active, max(0.0, now - last)))
    rank = {"quiet": 0, "failed": 1, "running": 2, "done": 3}
    return sorted(out, key=lambda r: rank[r.state])  # stable: newest first within a group


def _age(iso: str, now: float) -> str:
    try:
        then = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    s = max(0, int(now - then.timestamp()))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{s // size}{unit} ago"
    return f"{s}s ago"


_STYLE = """
body{font:15px/1.4 system-ui,sans-serif;margin:0 auto;max-width:960px;padding:12px;color:#1b1b1b}
a{color:inherit} h1{font-size:20px} .row{display:block;padding:10px 0;border-bottom:1px solid #ddd;
text-decoration:none} .task{font-weight:600;overflow-wrap:anywhere} .meta{color:#666;font-size:13px}
.badge{display:inline-block;border-radius:4px;padding:0 6px;font-size:12px;margin-right:6px;
color:#fff} .running{background:#2563eb} .quiet{background:#b45309} .failed{background:#b91c1c}
.done{background:#6b7280} pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;
background:#f5f5f5;padding:10px} textarea{width:100%;box-sizing:border-box;font:inherit}
button{font:inherit;padding:6px 14px;margin-top:6px}
"""


def _page(title: str, body: str, refresh: bool = False) -> str:
    meta = '<meta http-equiv="refresh" content="5">' if refresh else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{meta}<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body>{body}</body></html>"
    )


def list_page(root: Path, now: float) -> str:
    items = []
    listed = rows(root, now)
    for row in listed:
        r = row.record
        task = html.escape(" ".join(r.task.split())[:200]) or "(no task)"
        meta = " · ".join(
            part
            for part in (
                html.escape(r.agent or ""),
                html.escape(r.cwd),
                _age(r.started_at, now),
                f"quiet {int(row.quiet_s // 60)}m" if row.state == "quiet" else "",
                f"exit {r.returncode}" if r.returncode not in (None, 0) else "",
            )
            if part
        )
        items.append(
            f'<a class="row" href="/s/{html.escape(r.run_id)}">'
            f'<span class="badge {row.state}">{row.state}</span>'
            f'<span class="task">{task}</span><div class="meta">{meta}</div></a>'
        )
    attention = sum(row.needs_attention for row in listed)
    head = f"<h1>Rio sessions{f' · {attention} need attention' if attention else ''}</h1>"
    return _page("Rio", head + ("".join(items) or "<p>No sessions yet.</p>"), refresh=True)


def session_page(root: Path, run_id: str, token: str) -> str | None:
    run_dir = root / run_id
    if not run_id.isalnum() or not (run_dir / "run.json").is_file():
        return None
    history = load_session_history(run_dir)
    running = run_id in {run.run_id for run in list_active_runs(root)}
    steer = (
        f'<form method="post" action="/s/{run_id}/steer">'
        f'<input type="hidden" name="t" value="{html.escape(token)}">'
        '<textarea name="body" rows="3" placeholder="Steer this session" required></textarea>'
        "<button>Send</button></form>"
        if running
        else ""
    )
    body = (
        '<p><a href="/">← sessions</a></p>'
        f"<h1>{html.escape(' '.join(history.record.task.split())[:200])}</h1>{steer}"
        f"<pre>{html.escape(format_session_history(history))}</pre>"
    )
    return _page(f"Rio {run_id[:8]}", body, refresh=running)


def make_handler(
    token: str, root: Callable[[], Path], port: int
) -> type[http.server.BaseHTTPRequestHandler]:
    hosts = {f"{h}:{port}" for h in _LOOPBACK}

    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "rio-web"

        def log_message(self, format: str, *args: Any) -> None:
            return  # keep the terminal quiet; nothing secret should reach logs

        def _send(self, code: int, body: str, headers: dict[str, str] | None = None) -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
            )
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self, query: dict[str, list[str]]) -> tuple[bool, bool]:
            """``(ok, from_link)``: the token from the link or the cookie."""
            if self.headers.get("Host", "") not in hosts:
                return False, False
            given = query.get("t", [""])[0]
            if given and hmac.compare_digest(given, token):
                return True, True
            for part in self.headers.get("Cookie", "").split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE and hmac.compare_digest(value, token):
                    return True, False
            return False, False

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            ok, from_link = self._authorized(parse_qs(url.query))
            if not ok:
                self._send(
                    403,
                    _page("Rio", "<p>Open the link that <code>rio ext run web</code> printed.</p>"),
                )
                return
            if from_link:  # trade the token in the URL for a cookie, then drop it from the URL
                cookie = f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"
                self._send(303, "", {"Location": url.path or "/", "Set-Cookie": cookie})
                return
            now = time.time()
            if url.path == "/":
                self._send(200, list_page(root(), now))
                return
            parts = url.path.strip("/").split("/")
            if len(parts) == 2 and parts[0] == "s":
                page = session_page(root(), parts[1], token)
                if page is not None:
                    self._send(200, page)
                    return
            self._send(404, _page("Rio", "<p>Not found.</p>"))

        def do_POST(self) -> None:
            url = urlsplit(self.path)
            ok, _ = self._authorized({})
            length = int(self.headers.get("Content-Length", "0") or 0)
            if not ok or length > MAX_FORM_BYTES:
                self._send(403, _page("Rio", "<p>Forbidden.</p>"))
                return
            form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
            # The form carries the token too: a cross-site POST cannot know it.
            if not hmac.compare_digest(form.get("t", [""])[0], token):
                self._send(403, _page("Rio", "<p>Forbidden.</p>"))
                return
            parts = url.path.strip("/").split("/")
            body = form.get("body", [""])[0].strip()
            if len(parts) == 3 and parts[0] == "s" and parts[2] == "steer" and body:
                delivered = rio.steer(parts[1], body, sender="web", runs_root=root())
                note = "Sent." if delivered else "That session is no longer running."
                self._send(
                    200,
                    _page(
                        "Rio", f'<p>{note}</p><p><a href="/s/{html.escape(parts[1])}">Back</a></p>'
                    ),
                )
                return
            self._send(400, _page("Rio", "<p>Bad request.</p>"))

    return Handler


class WebServer(http.server.ThreadingHTTPServer):
    """The page on loopback, with its own secret ``token``."""

    daemon_threads = True

    def __init__(self, port: int = DEFAULT_PORT, root: Callable[[], Path] = runs_dir) -> None:
        self.token = secrets.token_urlsafe(24)
        super().__init__(("127.0.0.1", port), http.server.BaseHTTPRequestHandler)
        self.port = int(self.socket.getsockname()[1])
        self.RequestHandlerClass = make_handler(self.token, root, self.port)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?t={self.token}"


def web(argv: list[str], _ctx: ExtensionContext) -> int:
    """``rio ext run web [PORT]``."""
    port = DEFAULT_PORT
    if len(argv) == 1 and argv[0].isdigit():
        port = int(argv[0])
    elif argv:
        print("usage: rio ext run web [PORT]")
        return 2
    server = WebServer(port)
    print(f"Rio sessions: {server.url}", flush=True)
    print("Ctrl-C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def setup(rio_api: ExtensionAPI) -> None:
    rio_api.register_command(
        "web", web, description="Serve a local page of sessions, transcripts, and steering"
    )
