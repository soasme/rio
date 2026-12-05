"""Comparable outcome and cost measurements; missing usage stays unknown."""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter, defaultdict


def trace_metrics(trace: str) -> dict:
    """Measure one `rio run --output json` trace; the final meta line carries usage."""
    items = []
    for line in trace.splitlines():
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            items.append(item)
    meta = next((item["meta"] for item in reversed(items) if "meta" in item), None)
    outputs = [str(item.get("output", "")) for item in items if "bash" in item]
    return {
        "model_turns": meta["turn"] if meta else 0,
        "executions": len(outputs),
        "execution_errors": sum(
            not output.rsplit("\n", 1)[-1].startswith("[exit 0,") for output in outputs
        ),
        "context_tokens": meta["context"] if meta else None,
        "tokens": meta["input"] + meta["output"] if meta else None,
        "terminal": meta["status"] if meta else None,
        "provider_errors": sum("error" in item for item in items),
        "truncated_observations": sum("bytes omitted; full output:" in o for o in outputs),
        "dollars": meta["cost"] if meta and meta["cost"] > 0 else None,
        "input_tokens": meta["input"] - meta["cached"] if meta else 0,
        "cache_read_tokens": meta["cached"] if meta else 0,
        "cache_write_tokens": 0,
    }


def cache_hit_rate(rows: list[dict]) -> float | None:
    """Share of prompt tokens read from cache; None without reported prompt tokens."""
    read = sum(r.get("cache_read_tokens", 0) for r in rows)
    total = read + sum(r.get("input_tokens", 0) + r.get("cache_write_tokens", 0) for r in rows)
    return read / total if total else None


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


def aggregate(results: list[dict]) -> dict:
    groups = defaultdict(list)
    for result in results:
        groups[result["case"]].append(result)
    output = {}
    for case, rows in groups.items():
        passed = sum(r["passed"] for r in rows)
        times = [r["seconds"] for r in rows if "seconds" in r]
        successful = [r["seconds"] for r in rows if r["passed"] and "seconds" in r]
        turns = [r.get("model_turns", r.get("model_rounds", 0)) for r in rows]
        tokens = [r.get("tokens") for r in rows]
        dollars = [r.get("dollars") for r in rows]
        output[case] = {
            "trials": len(rows),
            "passed": passed,
            "pass_rate": passed / len(rows),
            "pass_rate_ci95": wilson(passed, len(rows)),
            "median_seconds": statistics.median(times) if times else None,
            "p95_seconds": percentile(times, 0.95),
            "median_success_seconds": statistics.median(successful) if successful else None,
            "median_model_turns": statistics.median(turns),
            "median_context_tokens": statistics.median(r.get("context_tokens") or 0 for r in rows),
            "cache_hit_rate": cache_hit_rate(rows),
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


def compare(baseline: dict, candidate: dict) -> dict:
    """Report each case separately. Never label a faster failed trial an improvement."""
    required = (
        "schema_version",
        "provider",
        "model",
        "thinking",
        "timeout",
        "fixtures_sha256",
        "harness_sha256",
        "dependencies_sha256",
        "endpoint_sha256",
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
