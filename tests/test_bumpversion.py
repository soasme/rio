"""Release preparation bumps the version and verifies before publishing."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock, call

import pytest
from scripts import bumpversion


@pytest.mark.parametrize("publish", [False, True])
def test_release_verifies_then_publishes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, publish: bool
) -> None:
    commands = []

    def run_checked(*args: str, cwd: Path) -> None:
        commands.append((args, cwd))
        if args[:2] == ("git", "clone"):
            clone = Path(args[-1])
            clone.mkdir()
            (clone / "pyproject.toml").write_text('version = "1.2.3"\n')
            (clone / "CHANGELOG.md").write_text("# 1.2.3\n")
        if args[-1] == "pytest":
            assert (cwd / "pyproject.toml").read_text() == 'version = "1.2.4"\n'
            assert (cwd / "CHANGELOG.md").read_text().startswith("# 1.2.4\n")

    diff = Mock(return_value="release diff\n")
    monkeypatch.setattr("sys.argv", ["bumpversion.py", "patch", *(["-y"] if publish else [])])
    monkeypatch.setattr(bumpversion, "repository_root", lambda: tmp_path)
    monkeypatch.setattr(bumpversion, "origin_url", lambda root: "test-origin")
    monkeypatch.setattr(bumpversion, "latest_release_commit", lambda root: "release")
    monkeypatch.setattr(bumpversion, "changelog_entries", lambda root, commit: ["* fix: example"])
    monkeypatch.setattr(bumpversion, "run_checked", run_checked)
    monkeypatch.setattr(bumpversion, "run", diff)

    bumpversion.main()

    clone = commands[1][1]
    expected = [
        ("git", "checkout", "main"),
        ("uv", "lock"),
        ("uv", "sync", "--locked", "--dev"),
        ("uv", "run", "--no-sync", "ruff", "check", "."),
        ("uv", "run", "--no-sync", "ruff", "format", "--check", "."),
        ("uv", "run", "--no-sync", "ty", "check"),
        ("uv", "run", "--no-sync", "pytest"),
        ("pnpm", "install", "--frozen-lockfile"),
        ("pnpm", "check"),
        (
            "uv",
            "run",
            "--no-sync",
            "tanny",
            "check",
            "--root",
            "packages/rio-subagents/src",
            "--root",
            "packages/rio-web/src",
            "src/rio/tools.py",
            "src/rio/extensions/config.py",
            "specs",
            "packages/rio-sandbox/specs",
            "packages/rio-subagents/src/rio_subagents/lifecycle.py",
            "packages/rio-subagents/specs",
            "packages/rio-memory/specs",
            "packages/rio-web/src/rio_web/policy.py",
            "packages/rio-web/specs",
            "packages/rio-web/ui/src/turn.ts",
            "packages/rio-waste-check/src/rio_waste_check/rules.py",
        ),
        ("lake", "build"),
    ]
    if publish:
        expected += [
            ("git", "add", "CHANGELOG.md", "pyproject.toml", "uv.lock"),
            ("git", "commit", "-m", "chore(release): 1.2.4"),
            ("git", "tag", "v1.2.4"),
            ("git", "push"),
            ("git", "push", "origin", "v1.2.4"),
        ]
    where = {
        ("lake", "build"): clone / "tests" / "lean",
        ("pnpm", "install", "--frozen-lockfile"): clone / "packages" / "rio-web" / "ui",
        ("pnpm", "check"): clone / "packages" / "rio-web" / "ui",
    }
    assert commands[1:] == [(command, where.get(command, clone)) for command in expected]
    assert diff.call_args == call(
        "git", "diff", "--", "CHANGELOG.md", "pyproject.toml", "uv.lock", cwd=clone
    )
