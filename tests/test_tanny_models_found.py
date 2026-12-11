"""Every file with inline contracts yields Tanny verdicts.

Tanny skips models whose ``temporal_typing`` import is hidden (``TYPE_CHECKING`` or
``try``/``except``) and still exits 0, so ``make check`` would pass while checking
nothing. This test fails instead.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTRACT_FILES = {
    "src/rio/tools.py": {"timeout_model", "window_model"},
    "packages/rio-subagents/src/rio_subagents/lifecycle.py": {
        "may_model",
        "ended_model",
        "may_start_model",
    },
}


@pytest.mark.skipif(shutil.which("tanny") is None, reason="tanny is not installed")
@pytest.mark.parametrize("path", sorted(CONTRACT_FILES))
def test_contract_models_are_checked(path: str) -> None:
    done = subprocess.run(
        ["tanny", "check", "--json", path],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    verdicts = json.loads(done.stdout)["verdicts"]
    found = {v["model"] for v in verdicts if v.get("status", v.get("verdict")) == "PASS"}
    assert found == CONTRACT_FILES[path], done.stdout
