"""Tests for the ephemeral thinking/progress block in ``rio run`` human mode."""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

import pytest

from rio import agents
from rio.cli import app, progress
from rio.cli.progress import (
    DEFAULT_FINAL_OUTPUT,
    ProgressDisplay,
    ProgressState,
    apply_event,
    clip_width,
    format_cost,
    format_tokens,
    load_final_output_template,
    render_final_footer,
    render_lines,
    sanitize_line,
)
from rio.extensions import RunUsage


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


def _write_fake_cli(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / name
    exe.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    exe.chmod(0o755)
    return exe


def _simulate_terminal(raw: str) -> tuple[list[str], int, bool]:
    """Minimal ANSI interpreter checking cursor-up/clear-line math and cursor visibility."""
    rows: list[str] = [""]
    row = 0
    cursor_visible = True
    tokens = re.split(r"(\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]|\r|\n)", raw)
    for tok in tokens:
        if not tok:
            continue
        if tok == "\x1b[?25l":
            cursor_visible = False
        elif tok == "\x1b[?25h":
            cursor_visible = True
        elif tok == "\r":
            continue
        elif tok == "\x1b[2K":
            rows[row] = ""
        elif tok == "\x1b[1A":
            row = max(0, row - 1)
        elif tok == "\n":
            row += 1
            while len(rows) <= row:
                rows.append("")
        elif tok.startswith("\x1b"):
            continue  # SGR color/dim/reset and OSC 8 hyperlink wrappers
        else:
            rows[row] += tok
    return rows, row, cursor_visible


@pytest.mark.parametrize(
    ("override", "stream", "term", "fmt", "expected"),
    [
        (None, _Tty(), "xterm", "compact", True),
        (None, io.StringIO(), "xterm", "compact", False),
        (None, _Tty(), "dumb", "compact", False),
        ("0", _Tty(), "xterm", "compact", False),
        ("1", io.StringIO(), "dumb", "compact", True),
        ("1", _Tty(), "xterm", "json", False),
        (None, _Tty(), "xterm", "json", False),
    ],
)
def test_progress_enabled_only_in_compact_human_mode(
    monkeypatch: pytest.MonkeyPatch,
    override: str | None,
    stream: io.StringIO,
    term: str,
    fmt: agents.OutputFormat,
    expected: bool,
) -> None:
    monkeypatch.setenv("TERM", term)
    if override is None:
        monkeypatch.delenv("RIO_PROGRESS", raising=False)
    else:
        monkeypatch.setenv("RIO_PROGRESS", override)
    assert progress.enabled(stream, output_format=fmt) is expected


def test_sanitize_and_clip_width_prevent_wrap_and_ansi_injection() -> None:
    assert sanitize_line("\x1b[31mhello\x1b[0m\t\x07world") == "hello  world"
    assert clip_width("abcdefghij", 7) == "abcd..."
    # CJK chars take 2 cells each: 3 chars = 6 cells fits; 4th overflows width 7.
    clipped = clip_width("你好世界测试", 7)
    assert clipped.endswith("...")
    assert len(clipped) <= 5


def test_apply_event_across_claude_codex_gemini_and_fallback() -> None:
    # Claude
    st = ProgressState()
    assert apply_event(st, {"type": "system", "subtype": "init", "model": "claude-sonnet"})
    assert st.detail == "claude-sonnet"
    assert apply_event(
        st,
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "thinking", "thinking": "Checking tests"},
                    {
                        "type": "tool_use",
                        "name": "mcp__rio__python",
                        "input": {"code": "# comment\nprint(open('a.py').read())"},
                    },
                ]
            },
        },
    )
    assert st.status == "Running python"
    assert st.detail == "print(open('a.py').read())"
    assert apply_event(
        st,
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "content": "[exit 0, 0.1s]"}]},
        },
    )
    assert st.status == "Thinking"
    assert not apply_event(st, {"type": "result", "subtype": "success", "result": "All done."})
    assert st.resolved_final_text() == "All done."

    # Codex
    cx = ProgressState()
    assert apply_event(
        cx, {"type": "item.completed", "item": {"type": "reasoning", "text": "Plan"}}
    )
    assert cx.status == "Thinking"
    assert cx.detail == "Plan"
    assert apply_event(
        cx,
        {
            "type": "item.started",
            "item": {"type": "mcp_tool_call", "tool": "python", "arguments": {"code": "x = 1"}},
        },
    )
    assert cx.status == "Running python"
    assert apply_event(
        cx,
        {"type": "item.completed", "item": {"type": "agent_message", "text": "Codex answer."}},
    )
    assert cx.resolved_final_text() == "Codex answer."

    # Gemini
    gm = ProgressState()
    assert apply_event(
        gm, {"type": "message", "role": "assistant", "content": "Hel", "delta": True}
    )
    assert apply_event(
        gm, {"type": "message", "role": "assistant", "content": "lo!", "delta": True}
    )
    assert gm.resolved_final_text() == "Hello!"
    assert not apply_event(gm, {"type": "result", "response": "Final Gemini response."})
    assert gm.resolved_final_text() == "Final Gemini response."

    # Fallback plain text
    fb = ProgressState()
    assert apply_event(fb, {"type": "rio.stdout", "text": "plain line"})
    assert fb.resolved_final_text() == "plain line"


def test_progress_display_erases_previous_block_and_restores_cursor() -> None:
    buf = io.StringIO()
    with ProgressDisplay(buf, columns=50, tick_interval_s=0) as display:
        assert display.drawn_lines == 1
        display.on_event(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "thinking", "thinking": "line 1\nline 2\nline 3"},
                    ]
                },
            }
        )
        assert display.drawn_lines == 4
        # Replace with a shorter block: previous 4 lines must be erased.
        display.on_event(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "mcp__rio__python", "input": {"code": "1+1"}},
                    ]
                },
            }
        )
        assert display.drawn_lines == 2

    assert display.drawn_lines == 0
    rows, final_row, cursor_visible = _simulate_terminal(buf.getvalue())
    assert cursor_visible is True
    assert final_row == 0
    assert all(line == "" for line in rows)


def test_render_lines_caps_body_height() -> None:
    st = ProgressState(status="Thinking", detail="\n".join(f"step {i}" for i in range(20)))
    lines = render_lines(st, elapsed_s=3.2, columns=80, max_body_lines=5)
    assert len(lines) == 6
    assert lines[0] == "Thinking (3s)"
    assert lines[-1] == "  step 19"


def test_cli_run_human_progress_erases_thinking_and_prints_only_final_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "claude",
        """
import json, sys
print(json.dumps({"type": "system", "subtype": "init", "model": "sonnet"}), flush=True)
print(json.dumps({
    "type": "assistant",
    "message": {"content": [{"type": "thinking", "thinking": "Analyzing repo"}]},
}), flush=True)
print(json.dumps({
    "type": "assistant",
    "message": {"content": [{
        "type": "tool_use",
        "name": "mcp__rio__python",
        "input": {"code": "print(1)"},
    }]},
}), flush=True)
print("noisy stderr warning", file=sys.stderr, flush=True)
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "result": "Final concise answer.",
    "total_cost_usd": 0.0042,
    "usage": {"input_tokens": 1000, "output_tokens": 240},
}), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setenv("RIO_PROGRESS", "1")
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    app(["run", "--cwd", str(project), "explain"])
    captured = capsys.readouterr()

    # Stdout contains ONLY the final text.
    assert captured.out == "Final concise answer.\n"
    # Stderr showed thinking progress, erased it, then printed default session | token | cost.
    assert "Analyzing repo" in captured.err
    assert "Running python" in captured.err
    assert "\x1b]8;;file://" in captured.err
    rows, _final_row, cursor_visible = _simulate_terminal(captured.err)
    assert cursor_visible is True
    visible = [line for line in rows if line]
    assert len(visible) == 1
    assert re.fullmatch(r"session:[0-9a-f]{8} \| 1,240 tokens \| \$0\.0042", visible[0])


def test_final_output_footer_customization_via_config_env_and_extension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Usage formatting helpers across providers
    u = RunUsage()
    u.ingest_event({"type": "thread.started", "thread_id": "thr-1"})
    u.ingest_event({"type": "turn.completed", "usage": {"input_tokens": 80, "output_tokens": 20}})
    assert u.session_id == "thr-1"
    assert format_tokens(u) == "100 tokens"
    assert format_cost(u) == "-"

    gm_usage = RunUsage()
    gm_usage.ingest_event({"type": "result", "stats": {"totalTokens": 1, "costUsd": 0.25}})
    assert format_tokens(gm_usage) == "1 token"
    assert format_cost(gm_usage) == "$0.25"

    rendered = render_final_footer(
        DEFAULT_FINAL_OUTPUT,
        run_id="abcdef123456",
        run_dir=tmp_path,
        agent="claude",
        model="sonnet",
        returncode=0,
        duration_s=1.5,
        usage=gm_usage,
        hyperlink=False,
    )
    assert rendered == f"{tmp_path.resolve()} | 1 token | $0.25"

    # Config template precedence: RIO_FINAL_OUTPUT > config.json > default
    cfg_home = tmp_path / "cfg"
    cfg_home.mkdir()
    (cfg_home / "config.json").write_text(
        json.dumps({"final_output": "{agent}:{model} ({tokens})"}), encoding="utf-8"
    )
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    assert load_final_output_template(cfg_home) == "{agent}:{model} ({tokens})"
    monkeypatch.setenv("RIO_FINAL_OUTPUT", "")
    assert load_final_output_template(cfg_home) == ""

    # End-to-end: empty RIO_FINAL_OUTPUT suppresses footer completely
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "claude",
        """
import json
print(json.dumps({"type": "result", "result": "Answer."}), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-cfg"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setenv("RIO_PROGRESS", "1")
    monkeypatch.setenv("RIO_FINAL_OUTPUT", "")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "proj"
    project.mkdir()

    app(["run", "--cwd", str(project), "hi"])
    captured = capsys.readouterr()
    assert captured.out == "Answer.\n"
    rows, final_row, cursor_visible = _simulate_terminal(captured.err)
    assert cursor_visible is True
    assert final_row == 0
    assert all(line == "" for line in rows)

    # End-to-end: extension final_output hook customizes both text and footer
    ext = tmp_path / "custom_out.py"
    ext.write_text(
        "from rio.extensions import ExtensionAPI, FinalOutputEvent, FinalOutputResult\n"
        "def setup(rio: ExtensionAPI) -> None:\n"
        "    def fmt(ev: FinalOutputEvent, _ctx: object) -> FinalOutputResult:\n"
        '        return FinalOutputResult(text=f"[ok] {ev.text}", footer=f"custom:{ev.agent}")\n'
        '    rio.on("final_output", fmt)\n',
        encoding="utf-8",
    )
    app(["run", "-e", str(ext), "--cwd", str(project), "hi"])
    captured = capsys.readouterr()
    assert captured.out == "[ok] Answer.\n"
    rows, _row, _vis = _simulate_terminal(captured.err)
    assert [line for line in rows if line] == ["custom:claude"]


def test_cli_run_json_ignores_progress_even_when_env_forced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "codex",
        """
import json
msg = {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}
print(json.dumps(msg), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setenv("RIO_PROGRESS", "1")
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    app(["run", "--agent", "codex", "--format=json", "--cwd", str(project), "do it"])
    captured = capsys.readouterr()
    assert captured.err == ""
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert [ev["type"] for ev in events] == ["item.completed", "rio.run"]
