from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any

import pytest

import rio_waste_check
from rio import mcp
from rio.extensions import AfterCmdEvent, ExtensionContext, ExtensionRuntime
from rio.sessions import SessionRecord, write_session_meta
from rio_waste_check import CALLS_FILE, Call, Cmd, files, findings, load, report


def _call(n: int, code: str, error: bool = False, output: str = "o", seconds: float = 0.1) -> Call:
    return Call(n, code, error, seconds, output)


def test_files_reads_and_writes_by_mode() -> None:
    code = (
        'a = open("src/app.py").read()\n'
        "open('notes.md', 'w').write(a)\n"
        'open("log.txt", "a+")\n'
        'open("/mnt/memory/index").read()\n'
        "open(name).read()\n"
    )
    assert files(code) == ({"src/app.py", "log.txt"}, {"notes.md", "log.txt"})


def test_findings_name_each_kind_of_waste() -> None:
    read = 'print(open("src/app.py").read())'
    calls = [
        _call(1, read, output="v1"),
        _call(2, 'print(open("README.md").read())'),
        _call(3, read, output="v1"),  # same code, same result
        _call(4, read, output="v1"),
        _call(5, 'open("src/app.py", "w").write("x")'),  # a change: reading again is fair
        _call(6, read, output="v2"),
        _call(7, "boom(", error=True),
        _call(8, "boom()", error=True),
        _call(9, "boom[]", error=True),
        _call(10, "ok = 1"),
    ]
    cmds = [Cmd("pytest -q", "exited", 1)] * 3 + [Cmd("make", "exited", 0)] * 4
    assert findings(calls, cmds) == [
        'Calls 1, 3 and 4 ran the same code for the same result: print(open("src/app.py").read())',
        "Read src/app.py 3 times while nothing changed it (calls 1, 3 and 4)",
        "3 errors in a row (calls 7 to 9)",
        "`pytest -q` failed 3 times",
    ]
    assert (
        findings(
            [_call(1, read), _call(2, 'open("src/app.py", "w")'), _call(3, read, output="o2")], []
        )
        == []
    )


def test_a_clean_run_reports_its_numbers_only() -> None:
    calls = [_call(1, "x = 1", seconds=2.0), _call(2, "y = 2", error=True, seconds=40.0)]
    assert report("abcdef123456", calls, []) == (
        "Run abcdef12: 2 python calls (1 failed, 42.0s), 0 commands; slowest: call 2, 40.0s\n"
        "Nothing wasted that rio-waste-check sees.\n"
    )


def _python(server: mcp.Server, n: int, code: str) -> str:
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": n,
            "method": "tools/call",
            "params": {"name": "python", "arguments": {"code": code}},
        }
    )
    assert reply is not None
    return reply["result"]["content"][0]["text"]


def test_a_run_records_each_call_and_waste_check_reads_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    runs = tmp_path / "runs"
    monkeypatch.setattr(rio_waste_check, "runs_dir", lambda: runs)
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("hello\n")
    run_dir = runs / "run1"
    run_dir.mkdir(parents=True)
    write_session_meta(run_dir, SessionRecord(run_id="run1", run_dir=run_dir, cwd=str(work)))
    rt = ExtensionRuntime()
    rt.load_setup("rio_waste_check", rio_waste_check.setup)
    server = mcp.Server(work, run_dir / "out", extensions=rt)
    try:
        for n in (1, 2, 3):
            assert "hello" in _python(server, n, 'print(open("a.txt").read())')
        _python(server, 4, "1/0")
        ctx = server.ext_ctx
        assert ctx is not None
        rt.dispatch_after_cmd(
            AfterCmdEvent("0", "pytest -q", "exited", run_dir / "x", returncode=2), ctx
        )
    finally:
        server.close()
    # the inbox removes run.json on close; `rio run` then writes the final record
    write_session_meta(run_dir, SessionRecord(run_id="run1", run_dir=run_dir, cwd=str(work)))

    path = run_dir / CALLS_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    entries: list[dict[str, Any]] = [json.loads(line) for line in path.read_text().splitlines()]
    assert [(e["kind"], e.get("n"), e.get("error")) for e in entries] == [
        ("python", 1, False),
        ("python", 2, False),
        ("python", 3, False),
        ("python", 4, True),
        ("cmd", None, None),
    ]
    assert len({e["output"] for e in entries[:3]}) == 1  # the status line's seconds do not count
    calls, cmds = load(run_dir)
    assert len(calls) == 4 and cmds == [Cmd("pytest -q", "exited", 2)]

    other = ExtensionContext(cwd=work, run_dir=tmp_path, run_id="cli", mode="run", runtime=rt)
    assert rt.run_command("waste-check", [], other) == 0
    out = capsys.readouterr().out
    assert out.startswith("Run run1: 4 python calls (1 failed, ")
    assert "- Calls 1, 2 and 3 ran the same code for the same result" in out
    assert "- Read a.txt 3 times while nothing changed it (calls 1, 2 and 3)" in out

    assert rt.run_command("waste-check", ["run1"], other) == 0
    assert rt.run_command("waste-check", ["nope1"], other) == 1
    assert rt.run_command("waste-check", ["../x"], other) == 2
    elsewhere = ExtensionContext(
        cwd=tmp_path, run_dir=tmp_path, run_id="cli", mode="run", runtime=rt
    )
    assert rt.run_command("waste-check", [], elsewhere) == 1
    assert "No run in" in capsys.readouterr().out


def test_load_skips_torn_lines(tmp_path: Path) -> None:
    (tmp_path / CALLS_FILE).write_text(
        '{"kind": "python", "n": 1, "code": "x", "error": false, "seconds": 0.1, "output": "d"}\n'
        '{"kind": "python", "n": \n'
        "[1, 2]\n"
    )
    calls, cmds = load(tmp_path)
    assert calls == [Call(1, "x", False, 0.1, "d")] and cmds == []
