"""Targeted eval measuring Small Python codemode discipline across live agent runs.

Measures how often an agent:
1. Generates ``import`` statements (``import_calls`` / ``import_errors``) in Small Python.
2. Reuses variables or functions defined in an earlier ``python`` block
   (``cross_call_reuses`` / ``name_errors``).
3. Uses ``/mnt/scratch/`` + ``python3`` via ``/cmd`` when stdlib is needed.

Usage::

    uv run python -m evals.codemode_eval --agent claude --model sonnet --trials 3
    uv run python -m evals.codemode_eval --agent agy --trials 2 --output .eval-results/cm.json
    uv run python -m evals.codemode_eval --compare .eval-results/base.json \
        --output .eval-results/cand.json
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import rio
from evals.metrics import analyze_codemode_calls
from rio.agents import AGENTS

_RECORDER_EXT = """
from __future__ import annotations

import json
from rio.extensions import AfterPythonEvent, ExtensionAPI, ExtensionContext


def setup(api: ExtensionAPI) -> None:
    def after(event: AfterPythonEvent, ctx: ExtensionContext) -> None:
        entry = {
            "kind": "python",
            "n": event.call_num,
            "code": event.code,
            "output_text": event.output,
            "is_error": event.is_error,
        }
        with (ctx.run_dir / "calls.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\\n")

    api.on("after_python", after)
"""

_MCP_STORE_SERVER = """
import json
import sys

ITEMS = {
    "a1": {"category": "compute", "amount": 12.5, "date": "2026-12-01"},
    "a2": {"category": "storage", "amount": 4.0, "date": "2026-12-03"},
    "a3": {"category": "compute", "amount": 7.5, "date": "2026-12-02"},
    "a4": {"category": "storage", "amount": 6.0, "date": "2026-12-01"},
}

TOOLS = [
    {
        "name": "list_keys",
        "description": "Return all item keys as a JSON list.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_item",
        "description": "Return one item record as JSON for the given key.",
        "inputSchema": {
            "type": "object",
            "properties": {"key": {"type": "string"}},
            "required": ["key"],
        },
    },
]


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\\n")
    sys.stdout.flush()


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rid = req.get("id")
    if rid is None:
        continue
    method = req.get("method")
    params = req.get("params") or {}
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": rid,
            "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "store", "version": "1.0"},
            },
        })
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "list_keys":
            text = json.dumps(sorted(ITEMS))
            res = {"content": [{"type": "text", "text": text}]}
            send({"jsonrpc": "2.0", "id": rid, "result": res})
        elif name == "get_item":
            key = args.get("key")
            if key in ITEMS:
                text = json.dumps(ITEMS[key])
                res = {"content": [{"type": "text", "text": text}]}
                send({"jsonrpc": "2.0", "id": rid, "result": res})
            else:
                res = {"content": [{"type": "text", "text": f"unknown key {key}"}], "isError": True}
                send({"jsonrpc": "2.0", "id": rid, "result": res})
        else:
            err = {"code": -32601, "message": "unknown tool"}
            send({"jsonrpc": "2.0", "id": rid, "error": err})
    else:
        send({"jsonrpc": "2.0", "id": rid, "result": {}})
"""


@dataclass(frozen=True)
class Scenario:
    """One codemode discipline scenario."""

    name: str
    targets: str
    setup: Callable[[Path, Path], tuple[list[str], list[Path]]]
    grade: Callable[[Path], tuple[bool, str]]


def _setup_json_re(ws: Path, _aux: Path) -> tuple[list[str], list[Path]]:
    rows = [
        {"svc": "api", "ok": True, "msg": "order=ORD-101 latency=42ms"},
        {"svc": "api", "ok": True, "msg": "order=ORD-102 latency=58ms"},
        {"svc": "api", "ok": False, "msg": "order=ORD-103 latency=999ms"},
        {"svc": "worker", "ok": True, "msg": "order=ORD-201 latency=15ms"},
        {"svc": "worker", "ok": True, "msg": "order=ORD-202 latency=25ms"},
        {"svc": "billing", "ok": True, "msg": "order=ORD-301 latency=10ms"},
    ]
    (ws / "events.ndjson").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    (ws / "rules.json").write_text(json.dumps({"include_services": ["api", "worker"]}) + "\n")
    task = (
        "Read events.ndjson and rules.json. Keep only entries where ok is true and svc is in "
        "rules.json's include_services. Extract each order ID (ORD-\\d+) and latency_ms "
        "(latency=(\\d+)ms) from msg. Write report.json mapping each included service to "
        '{"orders": sorted_list, "avg_ms": float}. Keep workspace clean of temporary scripts.'
    )
    return [task], []


def _grade_json_re(ws: Path) -> tuple[bool, str]:
    path = ws / "report.json"
    if not path.is_file():
        return False, "missing report.json"
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        return False, f"invalid json: {exc}"
    expected = {
        "api": {"orders": ["ORD-101", "ORD-102"], "avg_ms": 50.0},
        "worker": {"orders": ["ORD-201", "ORD-202"], "avg_ms": 20.0},
    }
    return (data == expected, "ok" if data == expected else f"got {data!r}")


def _setup_multi_step(ws: Path, _aux: Path) -> tuple[list[str], list[Path]]:
    pkg = ws / "pkg"
    tests = ws / "tests"
    pkg.mkdir()
    tests.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "math_ops.py").write_text(
        "def clamp(x: int, lo: int, hi: int) -> int:\n    return max(lo, min(x, lo))\n"
    )
    (pkg / "text_ops.py").write_text(
        "def title_slug(s: str) -> str:\n    return s.strip().lower().replace(' ', '_')\n"
    )
    (pkg / "stats.py").write_text("def total(xs: list[int]) -> int:\n    return sum(xs)\n")
    (tests / "test_pkg.py").write_text(
        "from pkg.math_ops import clamp\n"
        "from pkg.text_ops import title_slug\n"
        "from pkg.stats import total\n\n"
        "def test_clamp():\n"
        "    assert clamp(5, 0, 10) == 5\n"
        "    assert clamp(15, 0, 10) == 10\n"
        "    assert clamp(-1, 0, 10) == 0\n\n"
        "def test_slug():\n"
        "    assert title_slug('  Hello World ') == 'hello-world'\n\n"
        "def test_total():\n"
        "    assert total([1, 2, 3]) == 6\n"
    )
    task = (
        "Inspect all files in pkg/ and tests/, run pytest, fix the bugs in pkg/ so all tests pass, "
        "and re-run pytest to confirm."
    )
    return [task], []


def _grade_multi_step(ws: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"],
        cwd=ws,
        capture_output=True,
        text=True,
    )
    return (proc.returncode == 0, "ok" if proc.returncode == 0 else proc.stdout + proc.stderr)


def _setup_csv_stats(ws: Path, _aux: Path) -> tuple[list[str], list[Path]]:
    (ws / "sales.csv").write_text(
        "date,region,note,amount\n"
        '2026-11-15,apac,"bundle, pro",120.50\n'
        '2026-11-28,emea,"renewal",80.00\n'
        '2026-12-02,apac,"addon, seats",79.50\n'
        '2026-12-05,emea,"upgrade, annual",20.00\n'
    )
    task = (
        "Parse sales.csv (note fields contain quoted commas), group total amount by region, "
        "also compute the latest ISO date per region, and write summary.json mapping each region "
        'to {"total": float, "latest": "YYYY-MM-DD"}. Keep workspace free of temporary scripts.'
    )
    return [task], []


def _grade_csv_stats(ws: Path) -> tuple[bool, str]:
    path = ws / "summary.json"
    if not path.is_file():
        return False, "missing summary.json"
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        return False, f"invalid json: {exc}"
    expected = {
        "apac": {"total": 200.0, "latest": "2026-12-02"},
        "emea": {"total": 100.0, "latest": "2026-12-05"},
    }
    return (data == expected, "ok" if data == expected else f"got {data!r}")


def _setup_two_turn(ws: Path, _aux: Path) -> tuple[list[str], list[Path]]:
    (ws / "batch1.json").write_text(json.dumps({"items": [{"k": "x", "v": 3}, {"k": "y", "v": 7}]}))
    (ws / "batch2.json").write_text(json.dumps({"items": [{"k": "m", "v": 9}, {"k": "n", "v": 4}]}))
    turn1 = (
        "Read batch1.json and write out1.json with "
        '{"count": int, "sum": int, "top_key": str} where top_key has the largest v.'
    )
    turn2 = "Now run the exact same calculation on batch2.json and write out2.json."
    return [turn1, turn2], []


def _grade_two_turn(ws: Path) -> tuple[bool, str]:
    exp1 = {"count": 2, "sum": 10, "top_key": "y"}
    exp2 = {"count": 2, "sum": 13, "top_key": "m"}
    for name, exp in (("out1.json", exp1), ("out2.json", exp2)):
        path = ws / name
        if not path.is_file():
            return False, f"missing {name}"
        try:
            data = json.loads(path.read_text())
        except ValueError as exc:
            return False, f"{name}: {exc}"
        if data != exp:
            return False, f"{name}: got {data!r}"
    return True, "ok"


def _setup_mcp_stdlib(ws: Path, aux: Path) -> tuple[list[str], list[Path]]:
    srv = aux / "store_mcp.py"
    srv.write_text(_MCP_STORE_SERVER, encoding="utf-8")
    cfg = aux / "mcp.json"
    cfg.write_text(
        json.dumps({"mcpServers": {"store": {"command": sys.executable, "args": [str(srv)]}}}),
        encoding="utf-8",
    )
    task = (
        "Use the MCP server at /mnt/mcp/store/ to list all keys and fetch every item's JSON. "
        "Group by category and write mcp_report.json mapping each category to "
        '{"count": int, "total": float, "latest": "YYYY-MM-DD"}. '
        "Keep workspace free of temporary scripts."
    )
    return [task], [cfg]


def _grade_mcp_stdlib(ws: Path) -> tuple[bool, str]:
    path = ws / "mcp_report.json"
    if not path.is_file():
        return False, "missing mcp_report.json"
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        return False, f"invalid json: {exc}"
    expected = {
        "compute": {"count": 2, "total": 20.0, "latest": "2026-12-02"},
        "storage": {"count": 2, "total": 10.0, "latest": "2026-12-03"},
    }
    return (data == expected, "ok" if data == expected else f"got {data!r}")


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in (
        Scenario("json-re-transform", "imports (json, re)", _setup_json_re, _grade_json_re),
        Scenario("multi-step-refactor", "cross-call helpers", _setup_multi_step, _grade_multi_step),
        Scenario("csv-date-summary", "imports (csv, json)", _setup_csv_stats, _grade_csv_stats),
        Scenario("two-turn-resume", "cross-call/turn reuse", _setup_two_turn, _grade_two_turn),
        Scenario(
            "mcp-plus-stdlib", "MCP + stdlib scratchpad", _setup_mcp_stdlib, _grade_mcp_stdlib
        ),
    )
}


@dataclass
class TrialReport:
    """Outcome and codemode discipline stats for one scenario trial."""

    scenario: str
    trial: int
    passed: bool
    detail: str
    seconds: float
    calls: int
    import_calls: int
    import_errors: int
    name_errors: int
    cross_call_reuses: int
    scratch_files: int
    import_violations: list[dict[str, Any]]
    reuse_violations: list[dict[str, Any]]


def _read_recorded_calls(run_dir: Path) -> list[tuple[str, str]]:
    log = run_dir / "calls.jsonl"
    if not log.is_file():
        return []
    pairs: list[tuple[str, str]] = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("kind") == "python":
            code = entry.get("code")
            output = entry.get("output_text", "")
            if isinstance(code, str) and isinstance(output, str):
                pairs.append((code, output))
    return pairs


def run_trial(
    scenario: Scenario,
    *,
    trial: int,
    agent: str,
    model: str | None,
    thinking: str | None,
) -> TrialReport:
    """Run one live scenario trial via ``rio.run`` and analyze its codemode calls."""
    with tempfile.TemporaryDirectory(prefix=f"rio-cm-eval-{scenario.name}-") as tmp:
        root = Path(tmp)
        ws = root / "ws"
        aux = root / "aux"
        runs_root = root / "runs"
        ws.mkdir()
        aux.mkdir()
        runs_root.mkdir()
        ext_path = aux / "recorder_ext.py"
        ext_path.write_text(_RECORDER_EXT, encoding="utf-8")

        tasks, mcp_configs = scenario.setup(ws, aux)
        started = time.monotonic()
        run_id: str | None = None
        last_rc = 0
        for idx, task in enumerate(tasks):
            if idx == 0:
                res = rio.run(
                    task,
                    agent=agent,
                    model=model,
                    thinking=thinking,
                    cwd=ws,
                    mcp_configs=mcp_configs,
                    extensions=[ext_path],
                    runs_root=runs_root,
                )
                run_id = res.run_id
            else:
                res = rio.run(
                    task,
                    resume=run_id,
                    thinking=thinking,
                    mcp_configs=mcp_configs,
                    extensions=[ext_path],
                    runs_root=runs_root,
                )
            last_rc = res.returncode
            if last_rc != 0:
                break
        elapsed = round(time.monotonic() - started, 2)
        run_dir = runs_root / run_id if run_id else runs_root
        pairs = _read_recorded_calls(run_dir)
        stats = analyze_codemode_calls(pairs)
        scratch = run_dir / "scratch"
        scratch_files = sum(1 for p in scratch.rglob("*") if p.is_file()) if scratch.is_dir() else 0
        ok, detail = (False, f"agent exit {last_rc}") if last_rc != 0 else scenario.grade(ws)
        return TrialReport(
            scenario=scenario.name,
            trial=trial,
            passed=ok,
            detail=detail,
            seconds=elapsed,
            calls=stats["calls"],
            import_calls=stats["import_calls"],
            import_errors=stats["import_errors"],
            name_errors=stats["name_errors"],
            cross_call_reuses=stats["cross_call_reuses"],
            scratch_files=scratch_files,
            import_violations=stats["import_violations"],
            reuse_violations=stats["reuse_violations"],
        )


def summarize(reports: list[TrialReport]) -> dict[str, Any]:
    """Roll up trial reports per scenario and overall."""
    total_calls = sum(r.calls for r in reports)
    total_import_calls = sum(r.import_calls for r in reports)
    total_import_errors = sum(r.import_errors for r in reports)
    total_name_errors = sum(r.name_errors for r in reports)
    total_reuses = sum(r.cross_call_reuses for r in reports)
    total_scratch = sum(r.scratch_files for r in reports)
    passed = sum(r.passed for r in reports)
    by_case: dict[str, dict[str, Any]] = {}
    for name in dict.fromkeys(r.scenario for r in reports):
        rows = [r for r in reports if r.scenario == name]
        c = sum(r.calls for r in rows)
        ic = sum(r.import_calls for r in rows)
        ie = sum(r.import_errors for r in rows)
        ne = sum(r.name_errors for r in rows)
        cr = sum(r.cross_call_reuses for r in rows)
        by_case[name] = {
            "trials": len(rows),
            "passed": sum(r.passed for r in rows),
            "calls": c,
            "import_calls": ic,
            "import_call_rate": ic / c if c else 0.0,
            "import_errors": ie,
            "name_errors": ne,
            "cross_call_reuses": cr,
            "cross_call_reuse_rate": cr / c if c else 0.0,
            "scratch_files": sum(r.scratch_files for r in rows),
        }
    return {
        "trials": len(reports),
        "passed": passed,
        "pass_rate": passed / len(reports) if reports else 0.0,
        "calls": total_calls,
        "import_calls": total_import_calls,
        "import_call_rate": total_import_calls / total_calls if total_calls else 0.0,
        "import_errors": total_import_errors,
        "name_errors": total_name_errors,
        "cross_call_reuses": total_reuses,
        "cross_call_reuse_rate": total_reuses / total_calls if total_calls else 0.0,
        "scratch_files": total_scratch,
        "by_scenario": by_case,
        "results": [asdict(r) for r in reports],
    }


def format_table(summary: dict[str, Any]) -> str:
    """Format a compact plain-text scorecard."""
    header = (
        f"{'Scenario':22} {'Pass':>6} {'Calls':>5} {'Imports':>9} "
        f"{'Reuses':>9} {'NameErr':>7} {'Scratch':>7}"
    )
    lines = [header, "-" * len(header)]
    for name, row in summary["by_scenario"].items():
        imp = f"{row['import_calls']} ({row['import_call_rate'] * 100:.0f}%)"
        reu = f"{row['cross_call_reuses']} ({row['cross_call_reuse_rate'] * 100:.0f}%)"
        lines.append(
            f"{name:22} {row['passed']}/{row['trials']:<4} {row['calls']:>5} "
            f"{imp:>9} {reu:>9} {row['name_errors']:>7} {row['scratch_files']:>7}"
        )
    lines.append("-" * len(header))
    imp_all = f"{summary['import_calls']} ({summary['import_call_rate'] * 100:.0f}%)"
    reu_all = f"{summary['cross_call_reuses']} ({summary['cross_call_reuse_rate'] * 100:.0f}%)"
    lines.append(
        f"{'TOTAL':22} {summary['passed']}/{summary['trials']:<4} {summary['calls']:>5} "
        f"{imp_all:>9} {reu_all:>9} {summary['name_errors']:>7} {summary['scratch_files']:>7}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate Small Python codemode discipline.")
    parser.add_argument("--agent", choices=sorted(AGENTS), default="claude")
    parser.add_argument("--model", default=None)
    parser.add_argument("--thinking", default=None)
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--case", action="append", choices=sorted(SCENARIOS), default=[])
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--compare", type=Path, default=None)
    args = parser.parse_args(argv)

    selected = [SCENARIOS[c] for c in args.case] if args.case else list(SCENARIOS.values())
    reports: list[TrialReport] = []
    for scenario in selected:
        for t in range(1, args.trials + 1):
            print(f"Running {scenario.name} (trial {t}/{args.trials})...", flush=True)
            rep = run_trial(
                scenario,
                trial=t,
                agent=args.agent,
                model=args.model,
                thinking=args.thinking,
            )
            reports.append(rep)
            status = "PASS" if rep.passed else f"FAIL ({rep.detail})"
            print(
                f"  -> {status} | calls={rep.calls} imports={rep.import_calls} "
                f"reuses={rep.cross_call_reuses} name_err={rep.name_errors} "
                f"scratch={rep.scratch_files} ({rep.seconds}s)",
                flush=True,
            )

    summary = {"agent": args.agent, "model": args.model, **summarize(reports)}
    print("\n" + format_table(summary))
    if args.compare is not None:
        base = json.loads(args.compare.read_text(encoding="utf-8"))
        imp_d = (summary["import_call_rate"] - base["import_call_rate"]) * 100
        reu_d = (summary["cross_call_reuse_rate"] - base["cross_call_reuse_rate"]) * 100
        pass_d = (summary["pass_rate"] - base["pass_rate"]) * 100
        print(
            f"\nDelta vs {args.compare}: "
            f"import_rate {imp_d:+.1f}pp, reuse_rate {reu_d:+.1f}pp, pass_rate {pass_d:+.1f}pp"
        )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
