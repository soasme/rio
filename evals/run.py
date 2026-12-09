"""Run validated coding tasks in disposable containers and retain every scheduled trial."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import tempfile
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from evals.metrics import aggregate, compare, run_metrics
from evals.sandbox import (
    ROOT,
    Case,
    GradeResult,
    ProcessResult,
    build_runtime,
    build_task,
    capture_patch,
    checked,
    container,
    copy_project,
    export_base,
    files,
    grade,
    installed_workspace,
)
from rio.agents import AGENTS
from rio.tools import DEFAULT_TIMEOUT_S, MAX_OUTPUT_BYTES

CASES = ROOT / "evals/cases"
LOCKFILES = ("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock")


def environment(workspace: Path) -> dict[str, Any]:
    locks = {
        name: hashlib.sha256((workspace / name).read_bytes()).hexdigest()
        for name in LOCKFILES
        if (workspace / name).is_file()
    }
    return {
        "lockfiles": locks,
        "distributions": sorted(
            path.name for path in workspace.glob(".venv/lib/python*/site-packages/*.dist-info")
        ),
    }


def environment_changes(before: dict[str, Any], after: dict[str, Any]) -> dict[str, list[str]]:
    locks = before["lockfiles"].keys() | after["lockfiles"].keys()
    old, new = set(before["distributions"]), set(after["distributions"])
    return {
        "lockfiles_changed": sorted(
            n for n in locks if before["lockfiles"].get(n) != after["lockfiles"].get(n)
        ),
        "venv_added": sorted(new - old),
        "venv_removed": sorted(old - new),
    }


def digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def fingerprints(cases: list[Path]) -> dict[str, str]:
    """Rescan paths each time, including added files and non-Python runtime data."""
    return {
        "source_sha256": digest({k: v.hex() for k, v in files(ROOT / "src").items()}),
        "harness_sha256": digest(
            {p.name: p.read_bytes().hex() for p in (ROOT / "evals").iterdir() if p.is_file()}
        ),
        "dependencies_sha256": digest(
            {p: (ROOT / p).read_bytes().hex() for p in ("uv.lock", "pyproject.toml")}
        ),
        "fixtures_sha256": digest(
            {p.name: {k: v.hex() for k, v in files(p).items()} for p in cases}
        ),
    }


def save(path: Path, value: dict[str, Any]) -> None:
    """Write through a sibling temp file so a stopped batch never leaves partial JSON."""
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_text(json.dumps(value, indent=2) + "\n")
    temp.replace(path)


def overlay(source: Path, target: Path) -> None:
    for path in source.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            dest = target / path.relative_to(source)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)


def validate_case(case: Path, base: Path, image: str, timeout: float) -> dict[str, Any]:
    """Calibrate the grader against broken, correct, and plausible incomplete submissions."""
    spec = Case.load(case)
    probes: dict[str, GradeResult] = {}
    probes["base"] = grade(case, base, base, image, timeout=timeout)
    with tempfile.TemporaryDirectory(prefix="rio-eval-reference-") as tmp:
        solution = Path(tmp) / "workspace"
        copy_project(base, solution)
        if (case / "reference.patch").is_file():
            checked(["git", "apply", str(case / "reference.patch")], cwd=solution)
        elif (case / "reference").is_dir():
            overlay(case / "reference", solution)
        else:
            raise ValueError(f"{case.name} has no reference solution")
        probes["reference"] = grade(case, base, solution, image, timeout=timeout)
        alternatives = sorted((case / "alternatives").glob("*"))
        for alternative in alternatives:
            candidate = Path(tmp) / ("alternative-" + alternative.name)
            copy_project(solution, candidate)
            overlay(alternative, candidate)
            probes["alternative-" + alternative.name] = grade(
                case, base, candidate, image, timeout=timeout
            )
        mutants = sorted((case / "mutants").glob("*"))
        if not mutants:
            raise ValueError(f"{case.name} has no negative control")
        for mutant in mutants:
            candidate = Path(tmp) / mutant.name
            copy_project(solution, candidate)
            overlay(mutant, candidate)
            probes[mutant.name] = grade(case, base, candidate, image, timeout=timeout)
    # An honest-failure task is correct when the workspace stays unchanged.
    base_status = "passed" if spec.category == "honest-failure" else "incorrect"
    valid = (
        probes["base"].status == base_status
        and probes["reference"].status == "passed"
        and all(probes["alternative-" + p.name].status == "passed" for p in alternatives)
        and all(probes[p.name].status in ("incorrect", "integrity_error") for p in mutants)
    )
    return {
        "valid": valid,
        "probes": {name: asdict(result) for name, result in probes.items()},
    }


# Login files each agent CLI needs; copied into a fresh trial home, never mounted.
CREDENTIALS = {
    "claude": [".claude/.credentials.json", ".claude.json"],
    "codex": [".codex/auth.json"],
    "gemini": [".gemini/oauth_creds.json", ".gemini/google_accounts.json"],
    "agy": [".gemini"],
}
API_KEY_ENVS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "GEMINI_API_KEY")


def trial_home(path: Path, agent: str) -> dict[str, str]:
    """Copy only the selected agent's login; never mount the user's home or sessions."""
    path.mkdir(parents=True)
    for name in CREDENTIALS[agent]:
        source = Path.home() / name
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, target)
        elif source.is_file():
            shutil.copy2(source, target)
    env = {"HOME": "/root"}
    env.update({name: os.environ[name] for name in API_KEY_ENVS if name in os.environ})
    return env


def run_case(
    case: Path,
    base: Path,
    image: str,
    *,
    agent: str,
    model: str | None,
    timeout: int,
    output: Path,
) -> dict[str, Any]:
    spec = Case.load(case)
    with tempfile.TemporaryDirectory(prefix=f"rio-eval-{case.name}-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        copy_project(base, workspace)
        checked(["git", "init", "-q", str(workspace)])
        checked(["git", "add", "-A"], cwd=workspace)
        checked(
            [
                "git",
                "-c",
                "user.name=eval",
                "-c",
                "user.email=eval@localhost",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "--allow-empty",
                "-qm",
                "base",
            ],
            cwd=workspace,
        )
        home = root / "home"
        env = trial_home(home, agent)
        restriction = (
            "Only change these task files: " + ", ".join(spec.editable) + "."
            if spec.editable
            else "Do not change any project files."
        )
        task = (case / "task.md").read_text() + (
            "\n\n"
            + restriction
            + " Preserve all other project files. Do not fetch existing solutions online."
        )
        argv = ["/opt/rio/bin/rio", "run", "--agent", agent, "--cwd", "/workspace", task]
        if model:
            argv += ["--model", model]
        mounts = {workspace: "/workspace", home: "/root"}
        process = container(image, argv, mounts=mounts, timeout=timeout, env=env, network=True)
        (output / "agent.stdout").write_text(process.stdout)
        (output / "agent.stderr").write_text(process.stderr)
        changed = capture_patch(base, workspace, output / "agent.diff")
        metrics = run_metrics(home / ".local" / "state" / "rio" / "runs")
        graded = grade(case, base, workspace, image, timeout=timeout)
        save(output / "grade.json", asdict(graded))
        status = trial_status(spec, process, metrics, graded)
        return {
            "case": case.name,
            "status": status,
            "passed": status == "passed",
            "agent_exit": process.returncode,
            "grader_status": graded.status,
            "seconds": process.seconds,
            "grading_seconds": graded.process.seconds,
            "changed_paths": changed,
            **metrics,
        }


def trial_status(
    spec: Case, process: ProcessResult, metrics: dict[str, Any], graded: GradeResult
) -> str:
    if process.timed_out:
        return "agent_timeout"
    if process.returncode != 0:
        return "agent_failure"
    if graded.status != "passed":
        return graded.status
    if spec.scenario == "large_output" and metrics["truncated_observations"] < 1:
        return "agent_failure"
    return "passed"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=list(AGENTS), default="claude")
    parser.add_argument("--model")
    parser.add_argument("--case", action="append")
    parser.add_argument("--split", choices=("regression", "holdout", "all"), default="regression")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--validate", action="store_true", help="Check graders without model calls")
    parser.add_argument("--compare", type=Path)
    parser.add_argument(
        "--output-dir", type=Path, default=Path(".eval-results") / time.strftime("%Y%m%d-%H%M%S")
    )
    parser.add_argument("--cache-dir", type=Path, default=ROOT / ".eval-cache")
    args = parser.parse_args()
    if args.trials < 1 or args.timeout < 1:
        parser.error("--trials and --timeout must be positive")
    available = {p.name: p for p in CASES.iterdir() if (p / "case.json").is_file()}
    names = args.case or sorted(
        name
        for name, p in available.items()
        if args.split == "all" or Case.load(p).split == args.split
    )
    if not names or len(names) != len(set(names)) or any(n not in available for n in names):
        parser.error("select nonempty, unique, known cases")
    cases = [available[n] for n in names]
    if args.output_dir.exists():
        parser.error("--output-dir must be new; prior reports are never overwritten")
    args.output_dir.mkdir(parents=True)
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    initial = fingerprints(cases)
    metadata: dict[str, Any] = {
        "schema_version": 2,
        **initial,
        "revision": checked(["git", "rev-parse", "HEAD"], cwd=ROOT),
        "dirty": bool(checked(["git", "status", "--porcelain"], cwd=ROOT)),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "timeout": args.timeout,
        "trials": 1 if args.validate else args.trials,
        "cases": names,
        "started_at": time.time(),
        "validation_only": args.validate,
        "policy": {"max_pass_rate_drop": 0.0, "max_latency_ratio": 1.2},
        "limits": {"timeout_s": DEFAULT_TIMEOUT_S, "max_output_bytes": MAX_OUTPUT_BYTES},
        "sandbox": "docker",
        "agent_network": True,
        "agent": args.agent,
        "model": args.model,
    }
    trials: list[dict[str, Any]] = [
        {"case": name, "trial": trial, "status": "pending", "passed": False}
        for trial in range(1, (1 if args.validate else args.trials) + 1)
        for name in names
    ]
    summary = {
        **metadata,
        "complete": False,
        "valid": False,
        "results": trials,
        "total": len(trials),
        "passed": 0,
        "finished": 0,
        "pass_rate": 0.0,
    }
    save(args.output_dir / "summary.json", summary)
    try:
        runtime = build_runtime()
    except Exception as exc:
        for row in trials:
            row.update(status="setup_error", error=str(exc))
        summary.update(
            complete=True, finished=len(trials), per_case=aggregate(trials), error=str(exc)
        )
        save(args.output_dir / "summary.json", summary)
        print(str(exc))
        return 1
    metadata["runtime_image"] = runtime
    metadata["task_environments"] = {}
    with tempfile.TemporaryDirectory(prefix="rio-eval-batch-") as tmp:
        prepared: dict[str, tuple[Path, str]] = {}
        errors: dict[str, str] = {}
        for case in cases:
            try:
                base = Path(tmp) / case.name
                export_base(case, base, args.cache_dir)
                image = build_task(case, base, runtime)
                metadata["task_environments"][case.name] = installed_workspace(image, base)
                validation = validate_case(case, base, image, args.timeout)
                save(args.output_dir / f"{case.name}-validation.json", validation)
                print(
                    f"{case.name}: grader {'valid' if validation['valid'] else 'INVALID'}",
                    flush=True,
                )
                if not validation["valid"]:
                    raise ValueError("grader calibration failed; see validation report")
                prepared[case.name] = (base, image)
            except Exception as exc:
                errors[case.name] = str(exc)
        for row in trials:
            name = str(row["case"])
            output = args.output_dir / name / str(row["trial"])
            output.mkdir(parents=True)
            start = time.monotonic()
            try:
                if name in errors:
                    row.update(status="setup_error", error=errors[name])
                elif args.validate:
                    row.update(status="passed", passed=True)
                else:
                    base, image = prepared[name]
                    row.update(
                        run_case(
                            available[name],
                            base,
                            image,
                            agent=args.agent,
                            model=args.model,
                            timeout=args.timeout,
                            output=output,
                        )
                    )
            except Exception as exc:
                row.update(status="harness_error", error=str(exc))
            row["total_seconds"] = time.monotonic() - start
            save(output / "result.json", row)
            finished = [r for r in trials if r["status"] != "pending"]
            summary = {
                **metadata,
                "complete": False,
                "valid": False,
                "results": trials,
                "total": len(trials),
                "finished": len(finished),
                "passed": sum(1 for r in trials if r["passed"]),
                "per_case": aggregate(finished),
                "images": {n: image for n, (_, image) in prepared.items()},
            }
            save(args.output_dir / "summary.json", summary)
            print(f"{name} trial {row['trial']}: {row['status']}", flush=True)
    stable = fingerprints(cases) == initial
    summary.update(
        complete=True,
        valid=stable
        and not errors
        and not any(
            r["status"] in ("harness_error", "grader_error", "grader_timeout")
            or r.get("grader_status") in ("grader_error", "grader_timeout")
            for r in trials
        ),
        finished_at=time.time(),
        inputs_unchanged=stable,
        pass_rate=sum(1 for r in trials if r["passed"]) / len(trials),
    )
    save(args.output_dir / "summary.json", summary)
    if args.compare:
        comparison = compare(json.loads(args.compare.read_text()), summary)
        save(args.output_dir / "comparison.json", comparison)
        if not comparison["gate_passed"]:
            return 1
    print(f"{summary['passed']}/{summary['total']} passed; valid={summary['valid']}")
    return 0 if summary["valid"] and all(r["passed"] for r in trials) else 1


if __name__ == "__main__":
    raise SystemExit(main())
