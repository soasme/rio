"""Comparable outcome and cost measurements; missing usage stays unknown."""

from __future__ import annotations

import ast
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rio.tools import MAX_OUTPUT_BYTES

_IMPORT_ERROR_RE = re.compile(r"^(?:ModuleNotFoundError|ImportError):", re.MULTILINE)
_NAME_ERROR_RE = re.compile(r"^NameError:\s+name\s+'([^']+)'\s+is not defined", re.MULTILINE)


def _target_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        out: set[str] = set()
        for elt in node.elts:
            out |= _target_names(elt)
        return out
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    return set()


def _stmt_defined_names(stmts: Sequence[ast.stmt]) -> set[str]:
    """Top-level names bound by ``stmts`` (descending into control-flow blocks, not def/class)."""
    names: set[str] = set()
    for stmt in stmts:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                names |= _target_names(target)
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
            names |= _target_names(stmt.target)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            names |= _target_names(stmt.target)
            names |= _stmt_defined_names(stmt.body)
            names |= _stmt_defined_names(stmt.orelse)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None:
                    names |= _target_names(item.optional_vars)
            names |= _stmt_defined_names(stmt.body)
        elif isinstance(stmt, (ast.If, ast.While)):
            names |= _stmt_defined_names(stmt.body)
            names |= _stmt_defined_names(stmt.orelse)
        elif isinstance(stmt, ast.Try):
            names |= _stmt_defined_names(stmt.body)
            names |= _stmt_defined_names(stmt.orelse)
            names |= _stmt_defined_names(stmt.finalbody)
            for handler in stmt.handlers:
                if handler.name:
                    names.add(handler.name)
                names |= _stmt_defined_names(handler.body)
        elif isinstance(stmt, ast.Match):
            for case in stmt.cases:
                names |= _stmt_defined_names(case.body)
        if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for child in ast.walk(stmt):
                if isinstance(child, ast.NamedExpr):
                    names |= _target_names(child.target)
    return names


def _imported_modules(code: str) -> list[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.append(node.module or ".")
    return modules


def _defined_names(code: str) -> set[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    return _stmt_defined_names(tree.body)


def analyze_codemode_calls(calls: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """Measure stdlib import attempts and cross-call variable/function reuse across one run."""
    seen_defs: set[str] = set()
    import_calls = 0
    import_errors = 0
    name_errors = 0
    cross_call_reuses = 0
    import_violations: list[dict[str, Any]] = []
    reuse_violations: list[dict[str, Any]] = []

    for idx, (code, output) in enumerate(calls, 1):
        mods = _imported_modules(code)
        if mods:
            import_calls += 1
            import_violations.append({"call": idx, "modules": mods})
        if _IMPORT_ERROR_RE.search(output):
            import_errors += 1
        missing = _NAME_ERROR_RE.findall(output)
        if missing:
            name_errors += 1
            reused = [name for name in missing if name in seen_defs]
            if reused:
                cross_call_reuses += 1
                reuse_violations.append({"call": idx, "names": reused})
        seen_defs |= _defined_names(code)

    total = len(calls)
    return {
        "calls": total,
        "import_calls": import_calls,
        "import_call_rate": import_calls / total if total else 0.0,
        "import_errors": import_errors,
        "import_error_rate": import_errors / total if total else 0.0,
        "name_errors": name_errors,
        "name_error_rate": name_errors / total if total else 0.0,
        "cross_call_reuses": cross_call_reuses,
        "cross_call_reuse_rate": cross_call_reuses / total if total else 0.0,
        "import_violations": import_violations,
        "reuse_violations": reuse_violations,
    }


def _load_call_log(run_dir: Path) -> list[tuple[str, str]]:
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
            output = entry.get("output_text")
            if output is None and isinstance(entry.get("n"), int):
                out_file = run_dir / "out" / f"{entry['n']:04d}.txt"
                output = (
                    out_file.read_text(encoding="utf-8", errors="replace")
                    if out_file.is_file()
                    else ""
                )
            if isinstance(code, str) and isinstance(output, str):
                pairs.append((code, output))
    return pairs


def run_metrics(runs: Path, max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict[str, Any]:
    """Count Rio codemode calls, truncation, and codemode discipline errors from run artifacts."""
    outputs = sorted(runs.glob("*/out/[0-9]*.txt"))
    import_errors = 0
    name_errors = 0
    for out_file in outputs:
        text = out_file.read_text(encoding="utf-8", errors="replace")
        if _IMPORT_ERROR_RE.search(text):
            import_errors += 1
        if _NAME_ERROR_RE.search(text):
            name_errors += 1

    import_calls = 0
    cross_call_reuses = 0
    has_call_logs = False
    scratch_files = 0
    if runs.is_dir():
        for run_dir in sorted(p for p in runs.iterdir() if p.is_dir()):
            scratch = run_dir / "scratch"
            if scratch.is_dir():
                scratch_files += sum(1 for p in scratch.rglob("*") if p.is_file())
            pairs = _load_call_log(run_dir)
            if pairs:
                has_call_logs = True
                stats = analyze_codemode_calls(pairs)
                import_calls += stats["import_calls"]
                cross_call_reuses += stats["cross_call_reuses"]

    return {
        "executions": len(outputs),
        "truncated_observations": sum(o.stat().st_size > max_output_bytes for o in outputs),
        "import_errors": import_errors,
        "name_errors": name_errors,
        "import_calls": import_calls if has_call_logs else None,
        "cross_call_reuses": cross_call_reuses if has_call_logs else None,
        "scratch_files": scratch_files,
        "tokens": None,
        "dollars": None,
    }


def wilson(passed: int, trials: int) -> list[float]:
    """95% Wilson interval for one task's independent attempts."""
    z = 1.959963984540054
    p = passed / trials
    denominator = 1 + z * z / trials
    center = (p + z * z / (2 * trials)) / denominator
    half = z * math.sqrt(p * (1 - p) / trials + z * z / (4 * trials * trials)) / denominator
    return [max(0.0, center - half), min(1.0, center + half)]


def percentile(values: list[float], fraction: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    groups = defaultdict(list)
    for result in results:
        groups[result["case"]].append(result)
    output = {}
    for case, rows in groups.items():
        passed = sum(r["passed"] for r in rows)
        times = [r["seconds"] for r in rows if "seconds" in r]
        successful = [r["seconds"] for r in rows if r["passed"] and "seconds" in r]
        tokens = [r.get("tokens") for r in rows]
        dollars = [r.get("dollars") for r in rows]
        total_execs = sum(r.get("executions", 0) for r in rows)
        total_import_errors = sum(r.get("import_errors", 0) for r in rows)
        total_name_errors = sum(r.get("name_errors", 0) for r in rows)
        reuses = [r.get("cross_call_reuses") for r in rows]
        total_reuses = (
            sum(v for v in reuses if v is not None) if all(v is not None for v in reuses) else None
        )
        output[case] = {
            "trials": len(rows),
            "passed": passed,
            "pass_rate": passed / len(rows),
            "pass_rate_ci95": wilson(passed, len(rows)),
            "median_seconds": statistics.median(times) if times else None,
            "p95_seconds": percentile(times, 0.95),
            "median_success_seconds": statistics.median(successful) if successful else None,
            "median_executions": statistics.median(r.get("executions", 0) for r in rows),
            "import_errors": total_import_errors,
            "import_error_rate": total_import_errors / total_execs if total_execs else 0.0,
            "name_errors": total_name_errors,
            "name_error_rate": total_name_errors / total_execs if total_execs else 0.0,
            "cross_call_reuses": total_reuses,
            "cross_call_reuse_rate": (
                total_reuses / total_execs if total_reuses is not None and total_execs else None
            ),
            "scratch_files": sum(r.get("scratch_files", 0) for r in rows),
            "statuses": dict(
                Counter(r.get("status", "passed" if r["passed"] else "incorrect") for r in rows)
            ),
            "timeout_rate": sum(r.get("status") == "agent_timeout" for r in rows) / len(rows),
            # Failed attempts contribute to the numerator. Unknown usage stays unknown.
            "tokens_per_success": sum(t for t in tokens if t is not None) / passed
            if passed and all(t is not None for t in tokens)
            else None,
            "seconds_per_success": sum(times) / passed
            if passed and len(times) == len(rows)
            else None,
            "dollars_per_success": sum(d for d in dollars if d is not None) / passed
            if passed and all(d is not None for d in dollars)
            else None,
        }
    return output


def diagnose_case(baseline: dict[str, Any], candidate: dict[str, Any]) -> list[str]:
    """Return Pi-style A/B diagnostic flags for one paired case."""
    flags: list[str] = []
    base_rate = float(baseline["pass_rate"])
    cand_rate = float(candidate["pass_rate"])
    delta = cand_rate - base_rate
    if delta < 0:
        flags.append("negative-delta")
    elif delta == 0:
        flags.append("no-lift")
    if base_rate == 1.0:
        flags.append("control-saturated")
    if cand_rate == 1.0:
        flags.append("treatment-saturated")
    if (0.0 < base_rate < 1.0) or (0.0 < cand_rate < 1.0):
        flags.append("flaky")
    return flags


def compare(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Report each case separately. Never label a faster failed trial an improvement."""
    required = (
        "schema_version",
        "agent",
        "model",
        "timeout",
        "fixtures_sha256",
        "harness_sha256",
        "dependencies_sha256",
        "platform",
        "python",
        "limits",
        "sandbox",
        "agent_network",
        "policy",
        "task_environments",
    )
    for run in (baseline, candidate):
        if run.get("schema_version") != 2 or not run.get("complete") or not run.get("valid"):
            raise ValueError("Comparison requires complete, valid version-2 runs")
        if run.get("validation_only"):
            raise ValueError("Comparison requires model trials")
        planned = {(name, trial) for name in run["cases"] for trial in range(1, run["trials"] + 1)}
        observed = [(r["case"], r["trial"]) for r in run["results"]]
        if set(observed) != planned or len(observed) != len(planned):
            raise ValueError("Comparison requires every scheduled trial exactly once")
    for field in required:
        if field not in baseline or field not in candidate or baseline[field] != candidate[field]:
            raise ValueError(f"Comparison requires matching {field}")
    before, after = aggregate(baseline["results"]), aggregate(candidate["results"])
    if before.keys() != after.keys():
        raise ValueError("Comparison requires matching cases")
    comparison = {}
    for case, old in before.items():
        new = after[case]
        if old["trials"] != new["trials"]:
            raise ValueError("Comparison requires matching trial counts per case")
        a, b = old["median_success_seconds"], new["median_success_seconds"]
        comparison[case] = {
            "baseline": old,
            "candidate": new,
            "pass_rate_delta": new["pass_rate"] - old["pass_rate"],
            "successful_latency_ratio": b / a if a and b is not None else None,
            "flags": diagnose_case(old, new),
            "observed_improvement": new["pass_rate"] > old["pass_rate"]
            or (
                new["pass_rate"] == old["pass_rate"] == 1
                and a is not None
                and b is not None
                and b < a
            ),
            "regression": (
                new["pass_rate"] < old["pass_rate"] - candidate["policy"]["max_pass_rate_drop"]
                or (
                    new["pass_rate"] == old["pass_rate"] == 1
                    and a is not None
                    and b is not None
                    and b > a * candidate["policy"]["max_latency_ratio"]
                )
            ),
        }
    return {
        "cases": comparison,
        "gate_passed": not any(row["regression"] for row in comparison.values()),
        "note": "Observed differences are descriptive, not evidence of statistical significance. "
        "Repeat trials on both revisions; inspect failures and report regressions.",
    }
