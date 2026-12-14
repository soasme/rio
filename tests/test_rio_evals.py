"""Evaluation metrics must not turn failures or missing measurements into wins."""

from __future__ import annotations

import json
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from evals.metrics import aggregate, compare, run_metrics
from evals.run import environment, environment_changes
from evals.sandbox import (
    Case,
    ProcessResult,
    assess_grade,
    capture_patch,
    check_submission,
    checked,
    command,
    copy_project,
)


@pytest.mark.parametrize(
    "case", sorted((Path(__file__).parent.parent / "evals/cases").iterdir()), ids=lambda p: p.name
)
def test_every_case_file_loads(case: Path) -> None:
    Case.load(case)


def row(case: str, seconds: float, passed: bool = True) -> dict[str, Any]:
    return {
        "case": case,
        "seconds": seconds,
        "passed": passed,
        "executions": 2,
    }


def summary(*rows: dict[str, Any]) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    results = []
    for row in rows:
        counts[row["case"]] += 1
        results.append({**row, "trial": counts[row["case"]]})
    return {
        "schema_version": 2,
        "complete": True,
        "valid": True,
        "agent": "claude",
        "model": "fake",
        "timeout": 600,
        "fixtures_sha256": "fixtures",
        "harness_sha256": "harness",
        "dependencies_sha256": "dependencies",
        "platform": "fake",
        "python": "3.12",
        "limits": {},
        "sandbox": "docker",
        "agent_network": True,
        "task_environments": {},
        "cases": list(counts),
        "trials": max(counts.values()),
        "policy": {"max_pass_rate_drop": 0.0, "max_latency_ratio": 1.2},
        "results": results,
    }


def test_comparison_reports_all_four_cases_and_failed_speedup_is_not_a_win() -> None:
    names = ["001", "002", "003", "004"]
    baseline = summary(*(row(n, 10) for n in names))
    candidate = summary(*(row(n, 5, n != "004") for n in names))
    result = compare(baseline, candidate)
    assert set(result["cases"]) == set(names)
    assert result["cases"]["001"]["observed_improvement"]
    assert not result["cases"]["004"]["observed_improvement"]
    assert result["cases"]["004"]["successful_latency_ratio"] is None


@pytest.mark.parametrize("field", ["agent", "model", "timeout"])
def test_comparison_rejects_different_settings(field: str) -> None:
    baseline, candidate = summary(row("001", 10)), summary(row("001", 5))
    candidate[field] = "changed"
    with pytest.raises(ValueError, match=field):
        compare(baseline, candidate)


def test_comparison_rejects_unmatched_cases_or_trials() -> None:
    with pytest.raises(ValueError, match="cases"):
        compare(summary(row("001", 10)), summary(row("002", 5)))
    with pytest.raises(ValueError, match="trial"):
        compare(summary(row("001", 10)), summary(row("001", 5), row("001", 6)))


def outputs(runs: Path, *sizes: int) -> Path:
    out = runs / "run" / "out"
    out.mkdir(parents=True)
    for n, size in enumerate(sizes, 1):
        (out / f"{n:04d}.txt").write_bytes(b"x" * size)
    return runs


def test_run_metrics_count_calls_and_truncation(tmp_path: Path) -> None:
    metrics = run_metrics(outputs(tmp_path, 1, 5, 2), max_output_bytes=4)
    assert (metrics["executions"], metrics["truncated_observations"]) == (3, 1)


def test_unknown_usage_is_never_reported_as_zero(tmp_path: Path) -> None:
    metrics = run_metrics(tmp_path)
    assert metrics["tokens"] is metrics["dollars"] is None
    assert metrics["executions"] == 0


def test_success_time_excludes_failed_attempts_but_latency_keeps_them() -> None:
    result = aggregate([row("001", 10), row("001", 1, False)])["001"]
    assert result["median_seconds"] == 5.5
    assert result["median_success_seconds"] == 10
    assert result["pass_rate"] == 0.5


def test_environment_changes_report_new_lockfiles_and_venv_upgrades(tmp_path: Path) -> None:
    site = tmp_path / ".venv/lib/python3.11/site-packages"
    (site / "werkzeug-2.3.0.dist-info").mkdir(parents=True)
    (tmp_path / "poetry.lock").write_text("old")
    before = environment(tmp_path)
    assert environment_changes(before, environment(tmp_path)) == {
        "lockfiles_changed": [],
        "venv_added": [],
        "venv_removed": [],
    }
    (site / "werkzeug-2.3.0.dist-info").rename(site / "werkzeug-3.1.0.dist-info")
    (tmp_path / "uv.lock").write_text("new")
    (tmp_path / "poetry.lock").unlink()
    assert environment_changes(before, environment(tmp_path)) == {
        "lockfiles_changed": ["poetry.lock", "uv.lock"],
        "venv_added": ["werkzeug-3.1.0.dist-info"],
        "venv_removed": ["werkzeug-2.3.0.dist-info"],
    }


@pytest.mark.parametrize("field", ["harness_sha256", "dependencies_sha256", "agent", "policy"])
def test_comparison_requires_complete_matching_metadata(field: str) -> None:
    baseline = summary(row("001", 10))
    candidate = summary(row("001", 10))
    del candidate[field]
    with pytest.raises(ValueError, match=field):
        compare(baseline, candidate)


@pytest.mark.parametrize("change", [{"valid": False}, {"complete": False}, {"schema_version": 1}])
def test_invalid_or_partial_runs_cannot_compare(change: dict[str, Any]) -> None:
    baseline = summary(row("001", 10))
    candidate = {**baseline, **change}
    with pytest.raises(ValueError, match="complete, valid"):
        compare(baseline, candidate)


def test_missing_and_duplicate_trials_cannot_compare() -> None:
    baseline = summary(row("001", 10), row("001", 11))
    candidate = {**baseline, "results": baseline["results"][:1]}
    with pytest.raises(ValueError, match="scheduled"):
        compare(baseline, candidate)
    candidate["results"] = [baseline["results"][0]] * 2
    with pytest.raises(ValueError, match="scheduled"):
        compare(baseline, candidate)


def test_uncertainty_and_cost_include_failures() -> None:
    result = aggregate(
        [
            {**row("001", 10), "tokens": 10},
            {**row("001", 20, False), "tokens": 30, "status": "agent_timeout"},
        ]
    )["001"]
    assert result["tokens_per_success"] == 40
    assert result["seconds_per_success"] == 30
    assert result["timeout_rate"] == 0.5
    assert result["pass_rate_ci95"][0] < 0.1
    assert result["pass_rate_ci95"][1] > 0.9
    assert not compare(summary(row("001", 10)), summary(row("001", 13)))["gate_passed"]


@pytest.mark.parametrize("state", ["staged", "committed"])
def test_patch_preserves_all_changes_against_original_base(tmp_path: Path, state: str) -> None:
    base, candidate = tmp_path / "base", tmp_path / "candidate"
    base.mkdir()
    (base / "a.py").write_text("original\n")
    (base / "deleted.py").write_text("delete\n")
    copy_project(base, candidate)
    checked(["git", "init", "-q", str(candidate)])
    checked(["git", "add", "-A"], cwd=candidate)
    commit = [
        "git",
        "-c",
        "user.name=eval",
        "-c",
        "user.email=eval@localhost",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "-qm",
        "snapshot",
    ]
    checked(commit, cwd=candidate)
    (candidate / "a.py").write_text("changed\n")
    (candidate / "deleted.py").unlink()
    (candidate / "new.py").write_text("new\n")
    checked(["git", "add", "-A"], cwd=candidate)
    if state == "committed":
        checked(commit, cwd=candidate)
    output = tmp_path / "agent.diff"
    assert capture_patch(base, candidate, output) == ["a.py", "deleted.py", "new.py"]
    replay = tmp_path / "replay"
    copy_project(base, replay)
    checked(["git", "apply", str(output)], cwd=replay)
    assert (replay / "a.py").read_text() == "changed\n"
    assert (replay / "new.py").read_text() == "new\n"
    assert not (replay / "deleted.py").exists()


def test_grading_rejects_config_edits_and_symlinks(tmp_path: Path) -> None:
    base, candidate = tmp_path / "base", tmp_path / "candidate"
    base.mkdir()
    candidate.mkdir()
    spec = Case(category="test", editable=["src/*"], tests=["test"])
    (candidate / "pytest.ini").write_text("[pytest]\naddopts = --ignore=tests\n")
    (candidate / "src").mkdir()
    (candidate / "src/escape.py").symlink_to("/etc/passwd")
    assert check_submission(base, candidate, spec) == ["pytest.ini", "src/escape.py"]


@pytest.mark.parametrize("outcome", ["skipped", "failed", "xfailed"])
def test_zero_exit_does_not_override_test_outcome(tmp_path: Path, outcome: str) -> None:
    report = tmp_path / "tests.json"
    report.write_text(json.dumps({"collected": ["test"], "tests": {"test": outcome}}))
    assert assess_grade(ProcessResult(returncode=0, seconds=1), report, ["test"]).status != "passed"


def test_missing_tests_and_missing_report_are_grader_errors(tmp_path: Path) -> None:
    report = tmp_path / "tests.json"
    process = ProcessResult(returncode=0, seconds=1)
    assert assess_grade(process, report, ["test"]).status == "grader_error"
    report.write_text(json.dumps({"collected": [], "tests": {}}))
    assert assess_grade(process, report, ["test"]).status == "grader_error"
    assert (
        assess_grade(
            ProcessResult(returncode=None, seconds=1, timed_out=True), report, ["test"]
        ).status
        == "grader_timeout"
    )


@pytest.mark.parametrize(
    "body",
    [
        "import pytest\n\ndef test_check() -> None:\n    pytest.skip('skip')\n",
        "import os\n\ndef test_check() -> None:\n    os._exit(0)\n",
        "import pytest\n\n@pytest.mark.xfail\ndef test_check() -> None:\n    assert False\n",
    ],
)
def test_real_pytest_bypasses_do_not_pass(tmp_path: Path, body: str) -> None:
    import os

    plugin = Path(__file__).resolve().parents[1] / "evals/pytest_report.py"
    shutil.copy2(plugin, tmp_path / "rio_eval_report.py")
    (tmp_path / "grade.py").write_text(body)
    report = tmp_path / "tests.json"
    result = command(
        [sys.executable, "-m", "pytest", "-q", "-p", "rio_eval_report", "grade.py"],
        cwd=tmp_path,
        timeout=10,
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "RIO_EVAL_REPORT": str(report),
        },
    )
    assert assess_grade(result, report, ["grade.py::test_check"]).status != "passed"


def test_submission_that_breaks_collection_is_incorrect(tmp_path: Path) -> None:
    import os

    plugin = Path(__file__).resolve().parents[1] / "evals/pytest_report.py"
    shutil.copy2(plugin, tmp_path / "rio_eval_report.py")
    (tmp_path / "legacy.py").write_text("from public_api import add as add\n")
    (tmp_path / "public_api.py").write_text("from legacy import add as _add\n")
    (tmp_path / "grade.py").write_text(
        "from legacy import add\n\ndef test_check() -> None:\n    assert add\n"
    )
    report = tmp_path / "tests.json"
    result = command(
        [sys.executable, "-m", "pytest", "-q", "-p", "rio_eval_report", "grade.py"],
        cwd=tmp_path,
        timeout=10,
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "RIO_EVAL_REPORT": str(report),
        },
    )
    assert result.returncode == 2
    assert assess_grade(result, report, ["grade.py::test_check"]).status == "incorrect"


def test_process_timeout_is_bounded() -> None:
    result = command([sys.executable, "-c", "import time; time.sleep(60)"], timeout=0.05)
    assert result.timed_out and result.returncode is None
    assert result.seconds < 5


def test_manifest_detects_non_python_and_added_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals import run

    (tmp_path / "src").mkdir()
    (tmp_path / "evals").mkdir()
    (tmp_path / "uv.lock").write_text("lock")
    (tmp_path / "pyproject.toml").write_text("project")
    monkeypatch.setattr(run, "ROOT", tmp_path)
    old = run.fingerprints([])
    (tmp_path / "src/catalog.json").write_text("{}")
    assert run.fingerprints([])["source_sha256"] != old["source_sha256"]
    (tmp_path / "evals/new.py").write_text("# grader")
    assert run.fingerprints([])["harness_sha256"] != old["harness_sha256"]
    (tmp_path / "uv.lock").write_text("different")
    assert run.fingerprints([])["dependencies_sha256"] != old["dependencies_sha256"]


def test_setup_failure_retains_every_scheduled_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals import run

    cases = tmp_path / "cases"
    case = cases / "one"
    case.mkdir(parents=True)
    (case / "case.json").write_text(
        Case(category="test", editable=["app.py"], tests=["test"]).to_json()
    )
    output = tmp_path / "results"
    monkeypatch.setattr(run, "CASES", cases)
    monkeypatch.setattr(run, "fingerprints", lambda cases: {})
    monkeypatch.setattr(run, "checked", lambda *args, **kwargs: "revision")

    def broken_build() -> str:
        raise RuntimeError("Docker unavailable")

    monkeypatch.setattr(run, "build_runtime", broken_build)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "evals.run",
            "--validate",
            "--output-dir",
            str(output),
            "--cache-dir",
            str(tmp_path / "cache"),
        ],
    )
    assert run.main() == 1
    report = json.loads((output / "summary.json").read_text())
    assert report["complete"] and not report["valid"]
    assert report["total"] == report["finished"] == 1
    assert report["passed"] == 0
    assert report["results"][0]["status"] == "setup_error"


def test_executable_mode_change_is_part_of_submission(tmp_path: Path) -> None:
    base, candidate = tmp_path / "base", tmp_path / "candidate"
    base.mkdir()
    (base / "app.py").write_text("pass\n")
    copy_project(base, candidate)
    (candidate / "app.py").chmod(0o755)
    spec = Case(category="test", editable=[], tests=["test"])
    assert check_submission(base, candidate, spec) == ["app.py"]


def test_large_output_scenario_must_be_exercised(tmp_path: Path) -> None:
    from evals.run import trial_status
    from evals.sandbox import GradeResult

    spec = Case(category="runtime", editable=[], tests=["test"], scenario="large_output")
    process = ProcessResult(returncode=0, seconds=1)
    graded = GradeResult(status="passed", process=process)
    metrics = run_metrics(tmp_path)
    assert trial_status(spec, process, metrics, graded) == "agent_failure"
    assert trial_status(spec, process, {**metrics, "truncated_observations": 1}, graded) == "passed"


def test_agent_exit_failure_never_passes(tmp_path: Path) -> None:
    from evals.run import trial_status
    from evals.sandbox import GradeResult

    spec = Case(category="coding", editable=[], tests=["test"])
    process = ProcessResult(returncode=1, seconds=1)
    grade = GradeResult(status="passed", process=process)
    assert trial_status(spec, process, run_metrics(tmp_path), grade) == "agent_failure"


def test_trial_home_copies_only_the_agent_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals.run import trial_home

    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "auth.json").write_text("token")
    (home / ".codex" / "history.jsonl").write_text("private")
    (home / ".claude.json").write_text("other")
    monkeypatch.setattr(Path, "home", lambda: home)
    for name in ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "key")
    env = trial_home(tmp_path / "trial", "codex")
    assert env == {"HOME": "/root", "OPENAI_API_KEY": "key"}
    assert (tmp_path / "trial" / ".codex" / "auth.json").read_text() == "token"
    assert not (tmp_path / "trial" / ".codex" / "history.jsonl").exists()
    assert not (tmp_path / "trial" / ".claude.json").exists()


def test_runtime_docker_context_includes_all_wheel_force_includes(tmp_path: Path) -> None:
    import tomllib

    from evals.sandbox import ROOT, stage_runtime_context

    context = tmp_path / "ctx"
    context.mkdir()
    stage_runtime_context(context)
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    for src_rel in force_include:
        assert (context / src_rel).exists(), (
            f"Missing wheel force-include in eval context: {src_rel}"
        )
    assert (context / "Dockerfile").is_file()


def test_analyze_codemode_calls_detects_imports_and_cross_call_reuses() -> None:
    from evals.metrics import analyze_codemode_calls

    calls = [
        ("def sh(cmd):\n    return cmd\ndata = [1, 2]\n", "[exit 0, 0.0s]"),
        (
            "import json\nprint(json.dumps([1]))\n",
            'File "<codemode>", line 1\n'
            "ModuleNotFoundError: No module named 'json'\n"
            "[exit 1, 0.0s]",
        ),
        (
            "print(sh('ls'))\n",
            "File \"<codemode>\", line 1\nNameError: name 'sh' is not defined\n[exit 1, 0.0s]",
        ),
        (
            "print(never_defined_typo)\n",
            'File "<codemode>", line 1\n'
            "NameError: name 'never_defined_typo' is not defined\n"
            "[exit 1, 0.0s]",
        ),
        (
            "try:\n    from pathlib import Path\nexcept Exception:\n    pass\n",
            "[exit 0, 0.0s]",
        ),
    ]
    stats = analyze_codemode_calls(calls)
    assert stats["calls"] == 5
    assert stats["import_calls"] == 2
    assert stats["import_errors"] == 1
    assert stats["name_errors"] == 2
    assert stats["cross_call_reuses"] == 1
    assert stats["import_violations"] == [
        {"call": 2, "modules": ["json"]},
        {"call": 5, "modules": ["pathlib"]},
    ]
    assert stats["reuse_violations"] == [{"call": 3, "names": ["sh"]}]


def test_run_metrics_counts_codemode_errors_and_scratch_files(tmp_path: Path) -> None:
    run_dir = tmp_path / "run1"
    out_dir = run_dir / "out"
    scratch = run_dir / "scratch"
    out_dir.mkdir(parents=True)
    scratch.mkdir(parents=True)
    (out_dir / "0001.txt").write_text("x = 1\n")
    (out_dir / "0002.txt").write_text("ModuleNotFoundError: No module named 'json'\n")
    (out_dir / "0003.txt").write_text("NameError: name 'x' is not defined\n")
    (scratch / "parse.py").write_text("import json\n")
    (run_dir / "calls.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"kind": "python", "n": 1, "code": "x = 1\n"}),
                json.dumps({"kind": "python", "n": 2, "code": "import json\n"}),
                json.dumps({"kind": "python", "n": 3, "code": "print(x)\n"}),
            ]
        )
        + "\n"
    )
    metrics = run_metrics(tmp_path)
    assert metrics["executions"] == 3
    assert metrics["import_errors"] == 1
    assert metrics["name_errors"] == 1
    assert metrics["import_calls"] == 1
    assert metrics["cross_call_reuses"] == 1
    assert metrics["scratch_files"] == 1


def test_codemode_eval_scenarios_start_failing_and_summarize(tmp_path: Path) -> None:
    from evals.codemode_eval import SCENARIOS, TrialReport, format_table, summarize

    for name, scenario in SCENARIOS.items():
        ws = tmp_path / name / "ws"
        aux = tmp_path / name / "aux"
        ws.mkdir(parents=True)
        aux.mkdir(parents=True)
        tasks, _ = scenario.setup(ws, aux)
        assert tasks
        passed, _ = scenario.grade(ws)
        assert not passed, f"scenario {name} should fail before agent runs"

    summary = summarize(
        [
            TrialReport("json-re-transform", 1, True, "ok", 10.0, 4, 1, 1, 0, 0, 1, [], []),
            TrialReport("multi-step-refactor", 1, False, "err", 12.0, 6, 0, 0, 2, 1, 0, [], []),
        ]
    )
    assert summary["calls"] == 10
    assert summary["import_calls"] == 1
    assert summary["cross_call_reuses"] == 1
    assert summary["scratch_files"] == 1
    table = format_table(summary)
    assert "json-re-transform" in table and "TOTAL" in table
