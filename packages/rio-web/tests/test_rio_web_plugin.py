from __future__ import annotations

import http.client
import json
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

import rio
import rio_web
from rio.inbox import ActiveRun
from rio.sessions import SESSION_EVENTS_FILE, SessionRecord, write_session_meta
from rio_web import WebServer


def _record(root: Path, run_id: str, task: str, returncode: int | None, started: str) -> Path:
    run_dir = root / run_id
    run_dir.mkdir(parents=True)
    write_session_meta(
        run_dir,
        SessionRecord(
            run_id=run_id,
            run_dir=run_dir,
            task=task,
            agent="claude",
            cwd="/work/app",
            status="running" if returncode is None else "done",
            returncode=returncode,
            started_at=started,
            final_text="ok",
        ),
    )
    (run_dir / SESSION_EVENTS_FILE).write_text(
        json.dumps({"type": "result", "result": "ok"}) + "\n"
    )
    return run_dir


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    runs = tmp_path / "runs"
    _record(runs, "done1", "<script>alert(1)</script> tidy", 0, "2026-12-10T10:00:00+00:00")
    _record(runs, "fail1", "migrate db", 2, "2026-12-10T09:00:00+00:00")
    live = _record(runs, "live1", "write docs", None, "2026-12-10T11:00:00+00:00")
    stuck = _record(runs, "stuck1", "long e2e", None, "2026-12-10T08:00:00+00:00")
    old = time.time() - rio_web.QUIET_S - 60
    os.utime(stuck / SESSION_EVENTS_FILE, (old, old))
    del live
    active = [ActiveRun("live1", 1, "/work/app", ""), ActiveRun("stuck1", 1, "/work/app", "")]
    monkeypatch.setattr(rio_web, "list_active_runs", lambda _root: active)
    return runs


@pytest.fixture
def server(root: Path) -> Iterator[WebServer]:
    srv = WebServer(0, root=lambda: root)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _request(
    srv: WebServer,
    method: str,
    path: str,
    *,
    host: str | None = None,
    cookie: str | None = None,
    body: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    headers: dict[str, Any] = {"Host": host or f"127.0.0.1:{srv.port}"}
    if cookie:
        headers["Cookie"] = cookie
    data = None
    if body is not None:
        data = urlencode(body)
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    text = resp.read().decode()
    conn.close()
    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, text


def _cookie(srv: WebServer) -> str:
    return f"{rio_web.COOKIE}={srv.token}"


def test_token_and_host_are_required(server: WebServer) -> None:
    assert _request(server, "GET", "/")[0] == 403
    assert _request(server, "GET", "/?t=wrong")[0] == 403
    assert _request(server, "GET", f"/?t={server.token}", host="evil.example")[0] == 403
    assert (
        _request(server, "GET", "/", cookie=_cookie(server), host=f"evil:{server.port}")[0] == 403
    )
    status, headers, _ = _request(server, "GET", f"/?t={server.token}")
    assert status == 303 and headers["location"] == "/"
    assert (
        headers["set-cookie"]
        == f"{rio_web.COOKIE}={server.token}; HttpOnly; SameSite=Strict; Path=/"
    )
    status, headers, _ = _request(
        server, "GET", "/", host=f"localhost:{server.port}", cookie=_cookie(server)
    )
    assert status == 200
    assert headers["content-security-policy"].startswith("default-src 'none'")
    assert headers["x-frame-options"] == "DENY"


def test_list_orders_by_attention_and_escapes(server: WebServer) -> None:
    status, _, page = _request(server, "GET", "/", cookie=_cookie(server))
    assert status == 200
    assert "Rio sessions · 2 need attention" in page
    order = [page.index(f'href="/s/{run}"') for run in ("stuck1", "fail1", "live1", "done1")]
    assert order == sorted(order)
    assert '<span class="badge quiet">quiet</span>' in page
    assert "exit 2" in page
    assert "<script>" not in page and "&lt;script&gt;alert(1)&lt;/script&gt; tidy" in page
    assert 'name="viewport"' in page


def test_session_page(server: WebServer) -> None:
    status, _, page = _request(server, "GET", "/s/live1", cookie=_cookie(server))
    assert status == 200 and "write docs" in page and 'action="/s/live1/steer"' in page
    status, _, page = _request(server, "GET", "/s/done1", cookie=_cookie(server))
    assert status == 200 and "steer" not in page
    assert _request(server, "GET", "/s/nope", cookie=_cookie(server))[0] == 404
    assert _request(server, "GET", "/s/..", cookie=_cookie(server))[0] == 404


def test_steer(server: WebServer, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str, Path]] = []

    def fake_steer(run_id: str, body: str, *, sender: str, runs_root: Path) -> bool:
        sent.append((run_id, body, runs_root))
        return run_id == "live1"

    monkeypatch.setattr(rio, "steer", fake_steer)
    form = {"t": server.token, "body": "focus on the parser"}
    assert _request(server, "POST", "/s/live1/steer", body=form)[0] == 403  # no cookie
    no_token = {"body": "x"}
    assert (
        _request(server, "POST", "/s/live1/steer", cookie=_cookie(server), body=no_token)[0] == 403
    )
    status, _, page = _request(server, "POST", "/s/live1/steer", cookie=_cookie(server), body=form)
    assert status == 200 and "Sent." in page
    assert sent == [("live1", "focus on the parser", root)]
    _, _, page = _request(server, "POST", "/s/done1/steer", cookie=_cookie(server), body=form)
    assert "no longer running" in page
