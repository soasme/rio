from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rio.mcp import Server
from rio.meter import METER_FILE, Meter, format_meter, read_meter


def assistant(msg_id: str, inp: int, cached: int, out: int) -> dict[str, Any]:
    usage = {"input_tokens": inp, "cache_read_input_tokens": cached, "output_tokens": out}
    return {
        "type": "assistant",
        "message": {"id": msg_id, "model": "claude-opus-5-5", "usage": usage},
    }


def test_claude_messages_count_once_and_track_context() -> None:
    meter = Meter(started_at=0.0)
    assert meter.ingest_event(assistant("m1", 10, 1000, 50))
    assert not meter.ingest_event(assistant("m1", 10, 1000, 50))
    assert meter.ingest_event(assistant("m2", 20, 1100, 30))
    data = meter.to_dict()
    assert data["context_tokens"] == 1120
    assert data["tokens"] == 1010 + 50 + 1120 + 30
    assert data["cost_estimated"] is True


def test_reported_cost_wins_over_estimate() -> None:
    meter = Meter(started_at=0.0)
    meter.ingest_event(assistant("m1", 10, 0, 5))
    meter.ingest_event({"type": "result", "total_cost_usd": 0.5})
    assert meter.to_dict()["cost_usd"] == 0.5
    assert meter.to_dict()["cost_estimated"] is False


def test_codex_turns_add_up() -> None:
    meter = Meter(started_at=0.0)
    usage = {"input_tokens": 300, "output_tokens": 40}
    meter.ingest_event({"type": "turn.completed", "usage": usage})
    meter.ingest_event({"type": "turn.completed", "usage": usage})
    assert meter.to_dict()["tokens"] == 680
    assert meter.to_dict()["context_tokens"] == 300


def test_agy_steps_count_once_and_track_context() -> None:
    meter = Meter(started_at=0.0)
    step1 = {
        "event": "step_update",
        "step_update": {
            "step_index": 1,
            "state": "DONE",
            "step_type": "agent_response",
            "usage": {"input_tokens": 1000, "cache_read_tokens": 200, "output_tokens": 50},
        },
    }
    step2 = {
        "event": "step_update",
        "step_update": {
            "step_index": 3,
            "state": "DONE",
            "step_type": "agent_response",
            "usage": {"input_tokens": 400, "cache_read_tokens": 1200, "output_tokens": 30},
        },
    }
    assert meter.ingest_event(step1)
    assert not meter.ingest_event(step1)
    assert meter.ingest_event(step2)
    data = meter.to_dict()
    assert data["context_tokens"] == 1600
    assert data["tokens"] == 1200 + 50 + 1600 + 30


def test_format_omits_unknown_fields() -> None:
    assert format_meter(1, {"started_at": 100.0}, now=105.0) == "[meter: call 1 | 5s]"
    data = {
        "started_at": 0.0,
        "context_tokens": 41_200,
        "tokens": 1_250_000,
        "cost_usd": 0.4213,
        "cost_estimated": True,
    }
    assert format_meter(3, data, now=133.0) == (
        "[meter: call 3 | context 41.2k | 1.2M tokens | ~$0.42 | 2m13s]"
    )


def test_write_and_read_round_trip(tmp_path: Path) -> None:
    Meter(started_at=7.0).write(tmp_path)
    assert read_meter(tmp_path) == {
        "started_at": 7.0,
        "context_tokens": None,
        "tokens": 0,
        "cost_usd": None,
        "cost_estimated": False,
    }
    assert not (tmp_path / f".{METER_FILE}.tmp").exists()


def test_read_meter_ignores_missing_and_bad_files(tmp_path: Path) -> None:
    assert read_meter(tmp_path) is None
    (tmp_path / METER_FILE).write_text("{not json")
    assert read_meter(tmp_path) is None
    (tmp_path / METER_FILE).write_text(json.dumps({"tokens": 1}))
    assert read_meter(tmp_path) is None


def call(server: Server) -> str:
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "python", "arguments": {"code": "print(1)"}},
        }
    )
    assert response is not None
    return response["result"]["content"][0]["text"]


def test_python_result_ends_with_meter_inside_a_run(tmp_path: Path) -> None:
    Meter().write(tmp_path)
    server = Server(tmp_path, tmp_path / "out")
    try:
        lines = call(server).splitlines()
    finally:
        server.close()
    assert lines[-2].startswith("[exit 0")
    assert lines[-1].startswith("[meter: call 1 | ")


def test_standalone_mcp_has_no_meter(tmp_path: Path) -> None:
    server = Server(tmp_path, tmp_path / "out")
    try:
        assert "[meter:" not in call(server)
    finally:
        server.close()
