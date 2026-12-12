"""Every test runs with its own home, so Rio's state and config are never the user's."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _private_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Rio's dirs are $XDG_*_HOME/rio, else under ~, else a legacy ~/.rio: none is the user's
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
