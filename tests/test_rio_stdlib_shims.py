"""The small `json`, `os`, `os.path`, and `sys` modules in codemode."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

import rio


def _run(cwd: Path, code: str) -> str:
    with rio.Session(cwd=cwd) as session:
        return session.exec(code + "\n", timeout_s=10).text


def test_json_round_trips_and_reports_decode_errors(tmp_path: Path) -> None:
    text = _run(
        tmp_path,
        "import json\n"
        "json.dump({'b': [1, None], 'a': 'é'}, open('o.json', 'w'))\n"
        "print(json.load(open('o.json')))\n"
        "print(json.dumps({'b': 1, 'a': 2}, sort_keys=True, indent=1))\n"
        "try:\n    json.loads('{bad')\nexcept json.JSONDecodeError:\n    print('bad json')\n",
    )
    assert text.splitlines()[0] == "{'b': [1, None], 'a': 'é'}"
    assert '{\n "a": 2,\n "b": 1\n}' in text
    assert "bad json" in text


def test_os_lists_walks_and_tests_paths(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("hello")
    (tmp_path / "sub" / "b.txt").write_text("")
    text = _run(
        tmp_path,
        "import os\n"
        f"print(sorted(os.listdir('.')), os.getcwd() == {str(tmp_path.resolve())!r})\n"
        "print([(r, d, f) for r, d, f in os.walk('.')])\n"
        "print(os.path.isdir('sub'), os.path.isfile('a.txt'), os.path.exists('x'),"
        " os.path.getsize('a.txt'))\n"
        "print(os.path.join('a', 'b'), os.path.splitext('x/y.tar.gz'), os.path.dirname('/a/b'))\n"
        "print(os.listdir('/mnt/'))\n",
    )
    assert "['a.txt', 'sub'] True" in text
    assert "[('.', ['sub'], ['a.txt']), ('./sub', [], ['b.txt'])]" in text
    assert "True True False 5" in text
    assert "a/b ('x/y.tar', '.gz') /a" in text
    assert "'mcp'" in text


def test_os_matches_cpython_on_paths_json_and_error_types(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "d").mkdir()
    (tmp_path / "f").write_text("x")
    exprs = [
        "os.path.splitext('...a')",
        "os.path.splitext('a/.b.c')",
        "os.path.join('a', '', '/b', 'c')",
        "os.path.split('//a')",
        "os.path.exists('')",
        "sorted(os.listdir('d'))",
        "os.listdir('f')",
        "os.listdir('missing')",
        "[x for x in os.walk('missing')]",
        "json.dumps({'a': [1.5, None]}, indent=2, sort_keys=True)",
        "json.dumps(float('nan'), allow_nan=False)",
        "json.dumps([{1}], default=sorted)",
        "json.loads('{\"a\": [1, 2.5, null]}')",
    ]
    for expr in exprs:
        try:
            expected = repr(eval(expr, {"os": os, "json": json}))
        except Exception as exc:
            expected = f"EXC {type(exc).__name__}"
        code = (
            "import os, json\n"
            f"try:\n    print(repr({expr}))\n"
            "except Exception as e:\n    print('EXC', type(e).__name__)\n"
        )
        assert _run(tmp_path, code).splitlines()[0] == expected, expr


def test_os_denies_paths_outside_the_workspace_even_through_symlinks(tmp_path: Path) -> None:
    work = tmp_path / "work"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    (work / "out_dir").symlink_to(outside)
    (work / "out_file").symlink_to(outside / "secret.txt")
    text = _run(
        work,
        "import os\n"
        "def attempt(call, *args):\n"
        "    try:\n"
        "        return call(*args)\n"
        "    except (PermissionError, FileNotFoundError):\n"
        "        return 'denied'\n"
        "print(attempt(os.listdir, 'out_dir'))\n"
        "print(attempt(os.listdir, '..'))\n"
        f"print(attempt(os.listdir, {str(outside)!r}))\n"
        "print(attempt(os.path.getsize, 'out_file'))\n"
        f"print(attempt(os.path.getsize, {str(outside / 'secret.txt')!r}))\n"
        f"print(os.path.exists({str(outside / 'secret.txt')!r}), os.path.isdir('/etc'))\n"
        "print(os.path.exists('out_dir/secret.txt'), os.path.exists('../outside'))\n"
        "print([r for r, _, _ in os.walk('.')])\n",
    )
    assert text.splitlines()[:8] == [
        "denied",
        "denied",
        "denied",
        "denied",
        "denied",
        "False False",
        "False False",
        "['.']",
    ]
    assert "top secret" not in text


def test_os_walk_skips_symlink_loops_and_follows_no_links(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "loop").symlink_to(tmp_path)
    text = _run(tmp_path, "import os\nprint([r for r, _, _ in os.walk('.')])\n")
    assert text.splitlines()[0] == "['.', './sub']"


def test_os_keeps_the_workspace_boundary_and_has_no_process_access(tmp_path: Path) -> None:
    assert "PermissionError" in _run(tmp_path, "import os\nos.listdir('/etc')")
    assert "no attribute 'system'" in _run(tmp_path, "import os\nos.system('id')")


def test_sys_writes_output_and_exits_with_code(tmp_path: Path) -> None:
    text = _run(
        tmp_path, "import sys\nsys.stdout.write('hi\\n')\nprint('e', file=sys.stderr)\nsys.exit(3)"
    )
    assert text.startswith("hi\ne\n")
    assert "[exit 3, " in text
