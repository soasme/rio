"""The small `json`, `os`, `os.path`, and `sys` modules in codemode."""

from __future__ import annotations

from pathlib import Path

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


def test_os_keeps_the_workspace_boundary_and_has_no_process_access(tmp_path: Path) -> None:
    assert "PermissionError" in _run(tmp_path, "import os\nos.listdir('/etc')")
    assert "no attribute 'system'" in _run(tmp_path, "import os\nos.system('id')")


def test_sys_writes_output_and_exits_with_code(tmp_path: Path) -> None:
    text = _run(
        tmp_path, "import sys\nsys.stdout.write('hi\\n')\nprint('e', file=sys.stderr)\nsys.exit(3)"
    )
    assert text.startswith("hi\ne\n")
    assert "[exit 3, " in text
