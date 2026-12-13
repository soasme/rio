"""Tests for the ephemeral thinking/progress block in ``rio run`` human mode."""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from rio import agents
from rio.cli import app, progress
from rio.cli.progress import (
    DEFAULT_STATUS_BAR,
    DefaultCliUi,
    ProgressDisplay,
    ProgressState,
    apply_event,
    clip_ansi_width,
    clip_width,
    format_cost,
    format_duration,
    format_seconds,
    format_tokens,
    load_status_bar_template,
    osc8_link,
    render_lines,
    render_status_bar,
    sanitize_line,
)
from rio.extensions import (
    CliUiProvider,
    ExtensionAPI,
    ExtensionContext,
    ExtensionError,
    ExtensionRuntime,
    RunUiFinish,
    RunUiStart,
    RunUsage,
)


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
    "duration_api_ms": 1250,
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
    monkeypatch.delenv("RIO_STATUS_BAR", raising=False)
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    app(["run", "--cwd", str(project), "explain"])
    captured = capsys.readouterr()

    # Stdout contains ONLY the final text.
    assert captured.out == "Final concise answer.\n"
    # Stderr rendered the live top status bar + thinking progress, erased thinking,
    # and left the finalized status bar header on top (no footer).
    assert "Analyzing repo" in captured.err
    assert "Running python" in captured.err
    assert "\x1b]8;;file://" in captured.err
    rows, _final_row, cursor_visible = _simulate_terminal(captured.err)
    assert cursor_visible is True
    visible = [line for line in rows if line]
    assert len(visible) == 1
    assert re.fullmatch(
        r"session:[0-9a-f]{8} \| 1,240 tokens \| \$0\.0042 \| api 1\.2s / wall \d+\.\ds",
        visible[0],
    )


def test_default_cli_ui_status_bar_is_fixed_header_on_top_with_no_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RIO_STATUS_BAR", raising=False)
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    # Record stdout and stderr into one unified timeline to prove header precedes final text.
    timeline: list[tuple[str, str]] = []

    class _Stream(io.StringIO):
        def write(self, s: str) -> int:
            timeline.append(("stderr", s))
            return super().write(s)

    class _Stdout(io.StringIO):
        def write(self, s: str) -> int:
            timeline.append(("stdout", s))
            return super().write(s)

    err = _Stream()
    out = _Stdout()
    monkeypatch.setattr(sys, "stdout", out)

    ui = DefaultCliUi(columns=120, tick_interval_s=0)
    run_dir = tmp_path / "deadbeef0000"
    run_dir.mkdir()
    ui.start(
        RunUiStart(
            task="test",
            agent="claude",
            model="sonnet",
            thinking=None,
            cwd=tmp_path,
            stream=err,
            run_id="deadbeef0000",
            run_dir=run_dir,
        )
    )
    # Immediately after start: line 0 is live status bar, line 1 is Thinking (0s).
    assert ui._display is not None
    assert ui._display.drawn_lines == 2
    rows, _row, vis = _simulate_terminal(err.getvalue())
    assert vis is False
    assert rows[0].startswith("session:deadbeef | - | - | wall ")
    assert rows[1].startswith("Thinking (")

    # Event with tokens updates top status bar in realtime without leaving line 0.
    ui.on_event(
        {
            "type": "result",
            "result": "Done.",
            "duration_api_ms": 500,
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        }
    )
    rows_mid, _row, _vis = _simulate_terminal(err.getvalue())
    assert "session:deadbeef | 1,200 tokens | ~$0.0060 | api 0.5s / wall " in rows_mid[0]

    # Finish: header written to stderr BEFORE final text on stdout; no stderr write afterwards.
    timeline.clear()
    final_bar = "session:deadbeef | 1,200 tokens | ~$0.0060 | api 0.5s / wall 1.0s"
    ui.finish(
        RunUiFinish(
            text="Done.",
            status_bar=final_bar,
            run_id="deadbeef0000",
            run_dir=run_dir,
            agent="claude",
            model="sonnet",
            returncode=0,
            wall_duration_s=1.0,
            api_duration_s=0.5,
        )
    )
    stderr_indices = [
        i for i, (kind, chunk) in enumerate(timeline) if kind == "stderr" and final_bar in chunk
    ]
    stdout_indices = [
        i for i, (kind, chunk) in enumerate(timeline) if kind == "stdout" and "Done." in chunk
    ]
    assert len(stderr_indices) == 1
    assert len(stdout_indices) == 1
    assert stderr_indices[0] < stdout_indices[0]
    # No footer written after stdout final text
    assert all(kind != "stderr" for kind, _ in timeline[stdout_indices[0] + 1 :])


def test_clip_ansi_width_preserves_osc8_hyperlinks() -> None:
    linked = f"{osc8_link('file:///tmp/run', 'session:12345678')} | 1,240 tokens | $0.0042"
    clipped = clip_ansi_width(linked, 25)
    assert "\x1b]8;;file:///tmp/run\x1b\\" in clipped
    assert "\x1b]8;;\x1b\\" in clipped
    assert clipped.endswith("...")
    visible = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]", "", clipped)
    assert len(visible) <= 25


def test_status_bar_customization_via_config_env_and_extension(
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
    assert format_cost(gm_usage) == "$0.2500"

    rendered = render_status_bar(
        DEFAULT_STATUS_BAR,
        run_id="abcdef123456",
        run_dir=tmp_path,
        agent="claude",
        model="sonnet",
        returncode=0,
        duration_s=1.5,
        usage=gm_usage,
        hyperlink=False,
    )
    assert rendered == f"{tmp_path.resolve()} | 1 token | $0.2500 | wall 1.5s"

    # Config template precedence: RIO_STATUS_BAR > RIO_FINAL_OUTPUT > config.status_bar > default
    cfg_home = tmp_path / "cfg"
    cfg_home.mkdir()
    (cfg_home / "config.json").write_text(
        json.dumps({"status_bar": "{agent}:{model} ({tokens})"}), encoding="utf-8"
    )
    monkeypatch.delenv("RIO_STATUS_BAR", raising=False)
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    assert load_status_bar_template(cfg_home) == "{agent}:{model} ({tokens})"
    monkeypatch.setenv("RIO_STATUS_BAR", "")
    assert load_status_bar_template(cfg_home) == ""

    # End-to-end: empty RIO_STATUS_BAR suppresses status bar completely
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
    monkeypatch.setenv("RIO_STATUS_BAR", "")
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

    # End-to-end: extension final_output hook customizes both text and status bar
    ext = tmp_path / "custom_out.py"
    ext.write_text(
        "from rio.extensions import ExtensionAPI, FinalOutputEvent, FinalOutputResult\n"
        "def setup(rio: ExtensionAPI) -> None:\n"
        "    def fmt(ev: FinalOutputEvent, _ctx: object) -> FinalOutputResult:\n"
        "        return FinalOutputResult(\n"
        '            text=f"[ok] {ev.text}", status_bar=f"custom:{ev.agent}"\n'
        "        )\n"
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


def test_cost_estimation_four_decimals_and_api_wall_duration(tmp_path: Path) -> None:
    # Exact cost formats to 4 decimal places without tilde
    exact = RunUsage(input_tokens=1000, output_tokens=500, cost_usd=0.0042)
    assert format_cost(exact) == "$0.0042"
    assert format_cost(RunUsage(cost_usd=1.2)) == "$1.2000"

    # Estimated cost from tokens + model rate prefixes with ~$ and 4 decimals
    est = RunUsage()
    est.ingest_event({"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"})
    est.ingest_event(
        {
            "type": "result",
            "duration_api_ms": 2340,
            "duration_ms": 3100,
            "usage": {"input_tokens": 1000, "output_tokens": 200},
        }
    )
    # 1000 * $3/1M + 200 * $15/1M = $0.003 + $0.003 = $0.0060
    cost, is_estimated = est.resolved_cost()
    assert is_estimated is True
    assert cost == pytest.approx(0.006)
    assert format_cost(est) == "~$0.0060"
    assert est.api_duration_s == pytest.approx(2.34)
    assert est.to_dict()["cost_estimated"] is True
    assert est.to_dict()["estimated_cost_usd"] == pytest.approx(0.006)

    # Unknown model cannot estimate cost
    unknown = RunUsage(input_tokens=500, output_tokens=100, model="mystery-local-llm")
    assert unknown.resolved_cost() == (None, False)
    assert format_cost(unknown) == "-"

    # Gemini nested stats.models.*.api.totalLatencyMs extraction
    gem = RunUsage()
    gem.ingest_event(
        {
            "type": "result",
            "stats": {
                "totalTokens": 2000,
                "models": {
                    "gemini-2.5-pro": {"api": {"totalLatencyMs": 1400}},
                    "gemini-2.5-flash": {"api": {"totalLatencyMs": 600}},
                },
            },
        }
    )
    assert gem.api_duration_ms == 2000
    assert gem.api_duration_s == pytest.approx(2.0)

    # Duration formatting helpers & template placeholders
    assert format_seconds(4.24) == "4.2s"
    assert format_seconds(72.34) == "1m12.3s"
    assert format_duration(4.2, 3.1) == "api 3.1s / wall 4.2s"
    assert format_duration(4.2, None) == "wall 4.2s"

    rendered = render_status_bar(
        "{cost} | {duration} | api={api_duration} wall={wall_duration}",
        run_id="12345678",
        run_dir=tmp_path,
        agent="claude",
        model=None,
        returncode=0,
        duration_s=3.5,
        usage=est,
        hyperlink=False,
    )
    assert rendered == "~$0.0060 | api 2.3s / wall 3.5s | api=2.3s wall=3.5s"


def test_extension_register_ui_replaces_entire_cli_ui_and_respects_json_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "claude",
        """
import json
print(json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-4-5"}), flush=True)
print(json.dumps({
    "type": "assistant",
    "message": {"content": [{"type": "thinking", "thinking": "Working"}]},
}), flush=True)
print(json.dumps({
    "type": "result",
    "subtype": "success",
    "result": "Custom UI result.",
    "duration_api_ms": 800,
    "usage": {"input_tokens": 1000, "output_tokens": 200},
}), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.delenv("RIO_PROGRESS", raising=False)
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    example_ext = Path(__file__).resolve().parents[1] / "examples" / "extensions" / "custom_ui.py"
    assert example_ext.is_file()

    # Compact mode: custom UI takes over completely (even when stderr is not a TTY)
    app(["run", "-e", str(example_ext), "--cwd", str(project), "hello"])
    captured = capsys.readouterr()
    assert captured.out == "Custom UI result.\n"
    assert "[claude] starting..." in captured.err
    assert re.search(
        r"\[claude\] 3 events \| 1,200 tokens \| ~\$0\.0060 \| api 0\.8s / wall \d+\.\ds",
        captured.err,
    )
    # Default progress ANSI clear sequences were not emitted
    assert "\x1b[?25l" not in captured.err

    # JSON mode never activates custom UI
    app(["run", "-e", str(example_ext), "--format=json", "--cwd", str(project), "hello"])
    captured = capsys.readouterr()
    assert captured.err == ""
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert events[-1]["type"] == "rio.run"

    # rio ext list reports registered UI in compact and JSON formats
    app(["ext", "list", "-e", str(example_ext)])
    list_out = capsys.readouterr().out
    assert "UI:" in list_out
    assert "minimal-ui" in list_out

    app(["ext", "list", "-e", str(example_ext), "--format=json"])
    list_json = json.loads(capsys.readouterr().out)
    assert list_json["ui"]["name"] == "minimal-ui"
    assert list_json["ui"]["extension"] == "custom_ui"


def test_extension_register_ui_conflict_and_replaceable_rules() -> None:
    class _NoopUi:
        def start(self, info: RunUiStart) -> None:
            _ = info

        def on_event(self, event: dict[str, Any]) -> None:
            _ = event

        def finish(self, info: RunUiFinish) -> None:
            _ = info

    def _make(_info: RunUiStart, _ctx: ExtensionContext) -> _NoopUi:
        return _NoopUi()

    # Two non-replaceable UI extensions fail closed
    rt = ExtensionRuntime()
    rt.load_setup(
        "ui_one",
        lambda api: api.register_ui(CliUiProvider(name="ui-one", create=_make)),
    )
    with pytest.raises(ExtensionError, match="already registered"):
        rt.load_setup(
            "ui_two",
            lambda api: api.register_ui(CliUiProvider(name="ui-two", create=_make)),
        )
    prov = rt.ui_provider()
    assert prov is not None
    assert prov.name == "ui-one"

    # A replaceable extension's UI can be overridden by a later non-replaceable extension
    rt2 = ExtensionRuntime()

    def _setup_default(api: ExtensionAPI) -> None:
        api.register_ui(CliUiProvider(name="base-ui", create=_make))

    def _setup_override(api: ExtensionAPI) -> None:
        api.register_ui(CliUiProvider(name="override-ui", create=_make))

    rt2.load_setup("base", _setup_default, replaceable=True)
    rt2.load_setup("override", _setup_override)
    provider = rt2.ui_provider()
    assert provider is not None
    assert provider.name == "override-ui"


def test_apply_event_handles_agy_stream_json_and_usage() -> None:
    st = ProgressState()
    assert apply_event(st, {"event": "init", "conversation_id": "conv-1", "init": {"cwd": "/w"}})
    assert st.status == "Thinking"
    assert st.usage.session_id == "conv-1"

    assert apply_event(
        st,
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-1",
                "step_index": 1,
                "state": "DONE",
                "step_type": "agent_response",
                "duration_seconds": 2.5,
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 120,
                    "thinking_tokens": 80,
                    "cache_read_tokens": 500,
                    "total_tokens": 1120,
                },
            },
        },
    )
    assert st.status == "Thinking"
    assert st.detail == "80 thinking tokens"
    assert st.usage.effective_total_tokens == 1120
    assert st.usage.api_duration_ms == 2500

    assert apply_event(
        st,
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"CommandLine": "git status"}},
            },
        },
    )
    assert st.status == "Running run_command"
    assert st.detail == "git status"

    assert apply_event(
        st,
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "output": "On branch main"},
            },
        },
    )
    assert st.status == "Thinking"
    assert st.detail == "On branch main"

    assert apply_event(
        st,
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "ACTIVE",
                "step_type": "agent_response",
                "text_delta": "Updated ",
            },
        },
    )
    assert apply_event(
        st,
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "roadmap.",
                "duration_seconds": 1.5,
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 80,
                    "thinking_tokens": 20,
                    "cache_read_tokens": 900,
                    "total_tokens": 580,
                },
            },
        },
    )
    assert st.status == "Responding"
    assert st.detail == "Updated roadmap."
    assert st.usage.api_duration_ms == 4000

    assert not apply_event(
        st,
        {
            "event": "result",
            "result": {
                "conversation_id": "conv-1",
                "status": "SUCCESS",
                "response": "Updated roadmap.",
                "duration_seconds": 5.2,
                "usage": {
                    "input_tokens": 1500,
                    "output_tokens": 200,
                    "thinking_tokens": 100,
                    "cache_read_tokens": 1400,
                    "total_tokens": 1700,
                },
            },
        },
    )
    assert st.resolved_final_text() == "Updated roadmap."
    assert st.usage.effective_total_tokens == 1700
    assert st.usage.duration_ms == 5200
    assert st.usage.api_duration_ms == 4000


def test_rio_run_agy_human_mode_prints_final_text_and_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bin_dir = tmp_path / "bin"
    _write_fake_cli(
        bin_dir,
        "agy",
        """
import json
print(
    json.dumps({"event": "init", "conversation_id": "agy-conv-9", "init": {"cwd": "."}}),
    flush=True,
)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "step_index": 1,
        "state": "ACTIVE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls"}},
    },
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "step_index": 1,
        "state": "DONE",
        "step_type": "tool",
        "tool_name": "run_command",
        "tool_info": {"name": "run_command", "output": "README.md"},
    },
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "step_index": 2,
        "state": "ACTIVE",
        "step_type": "agent_response",
        "text_delta": "Done via agy.",
    },
}), flush=True)
print(json.dumps({
    "event": "step_update",
    "step_update": {
        "step_index": 2,
        "state": "DONE",
        "step_type": "agent_response",
        "duration_seconds": 1.2,
        "usage": {"input_tokens": 400, "output_tokens": 50, "total_tokens": 450},
    },
}), flush=True)
print(json.dumps({
    "event": "result",
    "result": {
        "conversation_id": "agy-conv-9",
        "status": "SUCCESS",
        "response": "Done via agy.",
        "duration_seconds": 1.5,
        "usage": {"input_tokens": 400, "output_tokens": 50, "total_tokens": 450},
    },
}), flush=True)
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("RIO_PROGRAM_STATUS", "0")
    monkeypatch.setenv("RIO_PROGRESS", "1")
    monkeypatch.delenv("RIO_STATUS_BAR", raising=False)
    monkeypatch.delenv("RIO_FINAL_OUTPUT", raising=False)
    monkeypatch.setattr(agents, "SYSTEM_BIN_DIRS", ())
    project = tmp_path / "project"
    project.mkdir()

    app(["run", "-a", "agy", "--cwd", str(project), "check files"])
    captured = capsys.readouterr()
    assert captured.out == "Done via agy.\n"
    assert "Running run_command" in captured.err
    assert "450 tokens" in captured.err
    assert "api 1.2s" in captured.err
