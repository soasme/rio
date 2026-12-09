"""XDG Base Directory layout with the legacy ``~/.rio`` fallback."""

from __future__ import annotations

from pathlib import Path

import pytest

from rio._util import config_dir, state_dir


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    return tmp_path


def test_defaults_follow_xdg(home: Path) -> None:
    assert config_dir() == home / ".config" / "rio"
    assert state_dir() == home / ".local" / "state" / "rio"


def test_env_vars_override_defaults(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "cfg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(home / "st"))
    assert config_dir() == home / "cfg" / "rio"
    assert state_dir() == home / "st" / "rio"
    # The spec ignores relative paths.
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative")
    assert config_dir() == home / ".config" / "rio"


def test_legacy_dir_is_used_until_xdg_dir_exists(home: Path) -> None:
    (home / ".rio").mkdir()
    assert config_dir() == home / ".rio"
    assert state_dir() == home / ".rio"
    (home / ".config" / "rio").mkdir(parents=True)
    assert config_dir() == home / ".config" / "rio"
    assert state_dir() == home / ".rio"
