"""`rio ext enable|disable`: edit config.json, never saving what fails to load."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rio import cli
from rio.extensions.config import toggled


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.chdir(tmp_path)
    return tmp_path / "config" / "rio" / "config.json"


def _ext(path: Path, body: str = "    pass\n") -> Path:
    path.write_text("def setup(rio):\n" + body)
    return path


def test_toggled_keeps_one_copy_and_the_others_in_order() -> None:
    assert toggled(("a", "b"), "c", True) == ("a", "b", "c")
    assert toggled(("a", "c", "b", "c"), "c", True) == ("a", "c", "b")
    assert toggled(("a", "c", "b", "c"), "c", False) == ("a", "b")


def test_enable_then_disable(cfg: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ext = _ext(tmp_path / "hello.py")
    cli.app(["ext", "enable", "hello.py"])
    cli.app(["ext", "enable", str(ext)])
    assert json.loads(cfg.read_text()) == {"extensions": [str(ext.resolve())]}
    assert cfg.stat().st_mode & 0o777 == 0o600
    cli.app(["ext", "disable", "hello.py"])
    cli.app(["ext", "disable", "hello.py"])
    assert json.loads(cfg.read_text()) == {"extensions": []}
    assert capsys.readouterr().out.splitlines() == [
        "hello.py enabled",
        f"{ext} is already enabled",
        "hello.py disabled",
        "hello.py is already disabled",
    ]


def test_enable_keeps_other_settings(cfg: Path, tmp_path: Path) -> None:
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"extensions": ["rio_x"], "net_policy": {"allow_hosts": ["a"]}}))
    ext = _ext(tmp_path / "hello.py")
    cli.app(["ext", "enable", str(ext)])
    assert json.loads(cfg.read_text()) == {
        "extensions": ["rio_x", str(ext.resolve())],
        "net_policy": {"allow_hosts": ["a"]},
    }


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("rio_no_such_ext", "No extension 'rio_no_such_ext'"),
        ("bad.py", "Extension 'bad.py' failed to load: boom"),
    ],
)
def test_enable_saves_nothing_that_fails_to_load(
    cfg: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, message: str
) -> None:
    _ext(tmp_path / "bad.py", "    raise RuntimeError('boom')\n")
    with pytest.raises(SystemExit):
        cli.app(["ext", "enable", name])
    assert message in capsys.readouterr().err.replace(str(tmp_path / "bad.py"), "bad.py")
    assert not cfg.exists()


def test_disable_works_while_the_extension_is_broken(cfg: Path, tmp_path: Path) -> None:
    bad = _ext(tmp_path / "bad.py", "    raise RuntimeError('boom')\n")
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"extensions": [str(bad)]}))
    cli.app(["ext", "disable", str(bad)])
    assert json.loads(cfg.read_text()) == {"extensions": []}


def test_unreadable_config_is_left_alone(
    cfg: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{not json")
    with pytest.raises(SystemExit):
        cli.app(["ext", "enable", str(_ext(tmp_path / "hello.py"))])
    assert "Cannot read" in capsys.readouterr().err
    assert cfg.read_text() == "{not json"
