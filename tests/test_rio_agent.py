"""The agent loop: one bash tool, an editable transcript, and a meter."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from rio.agent import BASH, Item, Meta, Session, bash, messages, run, truncate_middle
from rio.ai import AssistantMessage, FakeProvider, TextContent, ToolCall, Usage, UsageCost
from rio.ai.messages import malformed_tool_arguments
from rio.cli.render import render


def session(tmp_path: Path, task: str = "task") -> Session:
    created = Session.create(
        tmp_path / "session", Meta(cwd=str(tmp_path), provider="fake", model="m")
    )
    created.items.append({"user": task})
    return created


def call(args: dict[str, Any], name: str = "bash") -> ToolCall:
    return ToolCall(id="c", name=name, arguments=args)


def reply(text: str = "", *calls: ToolCall, **fields: Any) -> AssistantMessage:
    return AssistantMessage(
        content=[*([TextContent(text=text)] if text else []), *calls],
        stop_reason="toolUse" if calls else "stop",
        **fields,
    )


async def go(created: Session, *responses: AssistantMessage) -> tuple[bool, list[Item]]:
    published: list[Item] = []
    ok = await run(created, FakeProvider(responses), "system", published.append)
    return ok, published


async def test_reply_without_tool_call_ends_the_run(tmp_path: Path) -> None:
    created = session(tmp_path)
    ok, published = await go(created, reply("done, see a.txt"))
    assert ok
    assert published[0] == {"assistant": "done, see a.txt"}
    assert "meter" in published[1]
    assert created.meta.status == "done"
    assert created.meta.result == "done, see a.txt"
    saved = Session.open(created.path)
    assert saved.meta.status == "done"
    assert saved.items == created.items


async def test_bash_runs_in_cwd_and_result_is_appended(tmp_path: Path) -> None:
    created = session(tmp_path)
    (tmp_path / "hello.txt").write_text("hi")
    ok, published = await go(created, reply("", call({"command": "cat hello.txt"})), reply("ok"))
    assert ok
    item = published[0]
    assert item["bash"] == "cat hello.txt"
    assert item["output"] == "hi\n[exit 0, " + item["output"].split(", ", 1)[1]
    assert (created.path / "out" / "t001_c1.txt").read_text() == "hi"


async def test_model_sees_the_transcript_and_the_one_tool(tmp_path: Path) -> None:
    created = session(tmp_path, "fix it")
    provider = FakeProvider([reply("ok")])
    await run(created, provider, "system", lambda item: None)
    _, system, sent, tools = provider.calls[0]
    assert system == "system"
    assert tools == [BASH]
    assert [m.text for m in sent] == [m.text for m in messages([{"user": "fix it"}])]
    assert sent[0].cache


async def test_model_edit_of_the_transcript_is_sent_next(tmp_path: Path) -> None:
    created = session(tmp_path, "secret task")
    edit = f'echo \'[{{"note": "short"}}]\' > {created.transcript}'
    provider = FakeProvider([reply("", call({"command": edit})), reply("ok")])
    await run(created, provider, "system", lambda item: None)
    second = provider.calls[1][2][0].text
    assert "secret task" not in second
    assert second.startswith('{"note": "short"}\n{"bash"')


async def test_broken_edit_keeps_the_previous_transcript(tmp_path: Path) -> None:
    created = session(tmp_path, "task")
    provider = FakeProvider(
        [reply("", call({"command": f"echo nope > {created.transcript}"})), reply("ok")]
    )
    await run(created, provider, "system", lambda item: None)
    second = provider.calls[1][2][0].text
    assert second.startswith('{"user": "task"}')
    assert "could not be loaded" in second


@pytest.mark.parametrize(
    ("tool", "expected"),
    [
        (call({"command": "true"}, name="edit"), "unknown tool edit"),
        (call(malformed_tool_arguments('{"command": "ls')), "not valid JSON"),
        (call({"command": "true", "timeout_s": 0}), "timeout_s must be"),
        (call({"command": 1}), "command must be a string"),
    ],
)
async def test_invalid_calls_are_reported_not_run(
    tmp_path: Path, tool: ToolCall, expected: str
) -> None:
    _, published = await go(session(tmp_path), reply("", tool), reply("ok"))
    assert expected in published[0]["output"]


async def test_cut_off_reply_does_not_end_the_run(tmp_path: Path) -> None:
    created = session(tmp_path)
    cut = AssistantMessage(content=[TextContent(text="half")], stop_reason="length")
    ok, published = await go(created, cut, reply("whole"))
    assert ok
    assert {"harness": "the response was cut off at the output token limit"} in published
    assert created.meta.result == "whole"


async def test_provider_error_stops_with_error(tmp_path: Path) -> None:
    created = session(tmp_path)
    ok, published = await go(created, AssistantMessage(stop_reason="error", error_message="boom"))
    assert not ok
    assert published == [{"error": "boom"}]
    assert Session.open(created.path).meta.status == "error"


async def test_meter_counts_tokens_and_cost(tmp_path: Path) -> None:
    created = session(tmp_path)
    usage = Usage(input=10, cache_read=90, output=5, cost=UsageCost(total=0.5))
    _, published = await go(
        created, reply("", call({"command": "true"}), usage=usage), reply("ok", usage=usage)
    )
    assert published[1]["meter"].startswith(
        "turn 1 | context 100 tokens | in 100 (cached 90) out 5 | $0.50"
    )
    assert (created.meta.input, created.meta.cached, created.meta.cost) == (200, 180, 1.0)


async def test_timeout_kills_the_process_group(tmp_path: Path) -> None:
    out = tmp_path / "out.txt"
    result = await bash("echo start; sleep 30 & sleep 30", 1, tmp_path, out)
    assert result == "start\n[killed after 1s timeout]"


async def test_detached_job_does_not_block(tmp_path: Path) -> None:
    result = await bash("nohup sleep 30 > /dev/null 2>&1 &", 5, tmp_path, tmp_path / "o.txt")
    assert result.startswith("[exit 0, ")


def test_long_output_keeps_head_and_tail(tmp_path: Path) -> None:
    path = tmp_path / "o.txt"
    path.write_text("a" * 50 + "b" * 50)
    text = truncate_middle(path, 20)
    assert text.startswith("a" * 10 + "\n[80 bytes omitted; full output: ")
    assert text.endswith("]\n" + "b" * 10)


def test_render_prints_items(capsys: pytest.CaptureFixture[str]) -> None:
    render({"user": "task"})
    render({"assistant": "hello"})
    render({"bash": "ls", "output": "a\n[exit 0, 0.0s]"})
    render({"meter": "turn 1"})
    captured = capsys.readouterr()
    assert captured.out == "> task\n\nhello\n\n$ ls\na\n[exit 0, 0.0s]\n\n"
    assert captured.err == "[meter] turn 1\n"


def test_session_files_are_json(tmp_path: Path) -> None:
    created = session(tmp_path)
    created.save()
    assert json.loads(created.transcript.read_text()) == [{"user": "task"}]
    assert json.loads((created.path / "meta.json").read_text())["status"] == "running"
