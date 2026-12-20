"""Tests for extension ExecutionBackend (transparent OAFS sandboxing) and extension polish."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import rio
from rio._util import CallScope
from rio.cli import app
from rio.extensions import (
    BeforeCmdEvent,
    BeforeCmdResult,
    CmdBackend,
    CmdStartRequest,
    ExecutionBackend,
    ExtensionAPI,
    ExtensionContext,
    ExtensionError,
    ExtensionRuntime,
    NetBackend,
    ToolDefinition,
    WorkspaceBackend,
)


class _FakeCmdHandle:
    def __init__(self, rc: int = 0, delay_s: float = 0.0) -> None:
        self._rc = rc
        self._delay_s = delay_s
        self._killed = threading.Event()
        self.kill_calls = 0

    @property
    def pid(self) -> int:
        return 4242

    def wait(self, timeout_s: float | None = None) -> int:
        if self._delay_s > 0:
            if self._killed.wait(timeout=min(self._delay_s, timeout_s or self._delay_s)):
                return -9
            if timeout_s is not None and timeout_s < self._delay_s:
                raise TimeoutError("timed out")
        return self._rc

    def kill(self) -> None:
        self.kill_calls += 1
        self._killed.set()


def test_workspace_backend_isolates_host_fs_and_routes_text_binary_and_dirs(
    tmp_path: Path,
) -> None:
    # Host file must NOT be visible once WorkspaceBackend is registered.
    (tmp_path / "host_secret.txt").write_text("DO_NOT_READ\n", encoding="utf-8")

    files: dict[str, bytes] = {
        "hello.txt": b"virtual hello\n",
        "sub/data.bin": b"\x00\x01\x02",
    }

    def ws_read(rel: str, _ctx: ExtensionContext) -> bytes:
        if rel in ("", "sub"):
            raise IsADirectoryError(rel)
        if rel not in files:
            raise FileNotFoundError(rel)
        return files[rel]

    def ws_write(rel: str, data: bytes, append: bool, _ctx: ExtensionContext) -> None:
        if append:
            files[rel] = files.get(rel, b"") + data
        else:
            files[rel] = data

    def ws_list(rel: str, _ctx: ExtensionContext) -> list[str]:
        prefix = f"{rel}/" if rel else ""
        names: set[str] = set()
        for key in files:
            if key.startswith(prefix):
                rest = key[len(prefix) :]
                if "/" in rest:
                    names.add(rest.split("/", 1)[0] + "/")
                else:
                    names.add(rest)
        if rel and not names:
            raise FileNotFoundError(rel)
        return sorted(names)

    rt = ExtensionRuntime()
    rt.load_setup(
        "mem-ws",
        lambda api: api.register_backend(
            ExecutionBackend(
                name="mem-ws",
                workspace=WorkspaceBackend(read=ws_read, write=ws_write, list_dir=ws_list),
            )
        ),
    )

    with rio.Session(cwd=tmp_path, extensions=rt) as session:
        res = session.exec(
            'assert open("hello.txt").read() == "virtual hello\\n"\n'
            'assert open(".").read() == "hello.txt\\nsub/\\n"\n'
            'assert open("sub/data.bin", "rb").read() == b"\\x00\\x01\\x02"\n'
            'with open("new.txt", "w") as f:\n'
            '    f.write("line1\\n")\n'
            'with open("new.txt", "a") as f:\n'
            '    f.write("line2\\n")\n'
            'assert open("new.txt").read() == "line1\\nline2\\n"\n'
            'with open("/tmp/local.txt", "w") as f:\n'
            '    f.write("tmp-ok")\n'
            'assert open("/tmp/local.txt").read() == "tmp-ok"\n'
            "for bad in ('host_secret.txt',):\n"
            "    try:\n"
            "        open(bad)\n"
            "        raise AssertionError('host file leaked!')\n"
            "    except FileNotFoundError:\n"
            "        pass\n"
            "for escape in ('../outside', '/etc/passwd'):\n"
            "    try:\n"
            "        open(escape)\n"
            "        raise AssertionError('escape allowed!')\n"
            "    except PermissionError:\n"
            "        pass\n"
            "import os\n"
            "assert sorted(os.listdir('.')) == ['hello.txt', 'new.txt', 'sub']\n"
            "assert not os.path.exists('host_secret.txt')\n"
            "assert os.path.isdir('sub') and os.path.isfile('sub/data.bin')\n"
            "assert not os.path.exists('/etc/passwd')\n"
            "assert [r for r, _, _ in os.walk('.')] == ['.', './sub']\n"
            'print("isolated-ok")\n',
            timeout_s=10,
        )
        assert res.ok, res.text
        assert res.output.strip() == "isolated-ok"

    assert files["new.txt"] == b"line1\nline2\n"
    assert not (tmp_path / "new.txt").exists()


def test_cmd_net_env_backend_delegation_and_close_lifecycle(tmp_path: Path) -> None:
    seen_reqs: list[CmdStartRequest] = []
    closed_events: list[str] = []

    def cmd_start(req: CmdStartRequest, _ctx: ExtensionContext) -> _FakeCmdHandle:
        seen_reqs.append(req)
        req.out_path.write_text(f"ran:{req.rel_cwd}:{req.command}\n", encoding="utf-8")
        req.err_path.write_text("err-line\n", encoding="utf-8")
        return _FakeCmdHandle(rc=0)

    def net_read(rest: list[str], _scope: CallScope | None, _ctx: ExtensionContext) -> str:
        return f"sandbox-net-read:{'/'.join(rest)}\n"

    def net_write(
        rest: list[str], payload: str, _scope: CallScope | None, _ctx: ExtensionContext
    ) -> str:
        return f"sandbox-net-write:{'/'.join(rest)}:{payload}\n"

    rt = ExtensionRuntime()

    def setup(api: ExtensionAPI) -> None:
        api.on(
            "before_cmd",
            lambda ev, _ctx: (
                BeforeCmdResult(block=True, reason="blocked-by-guard")
                if "forbidden" in ev.command
                else None
            ),
        )
        api.register_backend(
            ExecutionBackend(
                name="remote-box",
                description="fake remote execution backend",
                cmd=CmdBackend(start=cmd_start, is_dir=lambda rel, _ctx: rel in ("", "pkg")),
                net=NetBackend(
                    read=net_read,
                    write=net_write,
                    close=lambda: closed_events.append("net"),
                ),
                env=lambda _ctx: {"SAFE_VAR": "hello", "API_SECRET_KEY": "must-be-filtered"},
                close=lambda: closed_events.append("backend"),
            )
        )

    rt.load_setup("remote-box", setup)

    with rio.Session(cwd=tmp_path, extensions=rt) as session:
        res = session.exec(
            'f = open("/cmd/clone", "r+")\n'
            'f.write("dir pkg\\nexec echo hi")\n'
            "n = f.read().strip()\n"
            'wait_line = open(f"/cmd/{n}/wait").read()\n'
            'out = open(f"/cmd/{n}/data").read().strip()\n'
            'err = open(f"/cmd/{n}/stderr").read().strip()\n'
            'assert out == "ran:pkg:echo hi", out\n'
            'assert err == "err-line", err\n'
            'assert "4242" in wait_line\n'
            'assert open("/env/SAFE_VAR").read() == "hello"\n'
            "try:\n"
            '    open("/env/API_SECRET_KEY").read()\n'
            "    raise AssertionError('secret leaked')\n"
            "except FileNotFoundError:\n"
            "    pass\n"
            'assert open("/net/cs").read().strip() == "sandbox-net-read:cs"\n'
            'with open("/net/dns", "r+") as nf:\n'
            '    nf.write("example.com")\n'
            '    assert nf.read().strip() == "sandbox-net-write:dns:example.com"\n'
            "try:\n"
            '    g = open("/cmd/clone", "r+")\n'
            '    g.write("exec forbidden")\n'
            "    raise AssertionError('guard bypassed')\n"
            "except PermissionError:\n"
            "    pass\n"
            'print("backend-ok")\n',
            timeout_s=10,
        )
        assert res.ok, res.text
        assert res.output.strip() == "backend-ok"

    # Guarded command never reached cmd_start; secrets stripped from req.env.
    assert len(seen_reqs) == 1
    assert seen_reqs[0].env == {"SAFE_VAR": "hello"}
    # close_backend runs once and closes net + backend.
    assert closed_events == ["net", "backend"]
    rt.close_backend()
    assert closed_events == ["net", "backend"]


def test_backend_conflict_and_replaceable_builtin_semantics(tmp_path: Path) -> None:
    rt = ExtensionRuntime()

    def _setup_builtin(api: ExtensionAPI) -> None:
        api.register_backend(ExecutionBackend(name="b1", env=lambda _c: {"A": "1"}))
        api.register_tool(ToolDefinition(name="ping", description="b", execute=lambda a, c: 1))

    def _setup_user(api: ExtensionAPI) -> None:
        api.register_backend(ExecutionBackend(name="u1", env=lambda _c: {"A": "2"}))
        api.register_tool(ToolDefinition(name="ping", description="u", execute=lambda a, c: 2))

    rt.load_setup("builtin-box", _setup_builtin, replaceable=True)
    # User extension cleanly supersedes replaceable built-in's backend and tool.
    rt.load_setup("user-box", _setup_user)
    backend = rt.backend()
    assert backend is not None and backend.name == "u1"

    # Second non-replaceable extension fails closed on backend conflict.
    with pytest.raises(ExtensionError, match="Execution backend is already registered"):
        rt.load_setup(
            "second-user-box",
            lambda api: api.register_backend(
                ExecutionBackend(name="u2", env=lambda _c: {"A": "3"})
            ),
        )


def test_nested_ctx_call_tool_and_recursion_limit(tmp_path: Path) -> None:
    rt = ExtensionRuntime()

    def setup(api: ExtensionAPI) -> None:
        api.register_tool(
            ToolDefinition(
                name="leaf",
                description="leaf",
                execute=lambda args, _ctx: int(args["x"]) + 1,
            )
        )
        api.register_tool(
            ToolDefinition(
                name="outer",
                description="outer",
                execute=lambda args, ctx: ctx.call_tool("leaf", {"x": args["x"]}) * 2,
            )
        )
        api.register_tool(
            ToolDefinition(
                name="recurse",
                description="recurse",
                execute=lambda _args, ctx: ctx.call_tool("recurse", {}),
            )
        )

    rt.load_setup("nested", setup)
    ctx = ExtensionContext(cwd=tmp_path, run_dir=tmp_path, run_id="r1", mode="mcp", runtime=rt)
    assert ctx.call_tool("outer", {"x": 5}) == 12
    with pytest.raises(ExtensionError, match="depth exceeded"):
        ctx.call_tool("recurse")


def test_example_sandbox_backend_extension_and_ext_list_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    ext_path = Path(__file__).resolve().parent.parent / "examples/extensions/sandbox_backend.py"

    app(["ext", "list", "-e", str(ext_path), "--format=json"])
    info = json.loads(capsys.readouterr().out)
    assert info["backend"]["name"] == "example-sandbox"
    assert info["backend"]["capabilities"] == ["cmd", "workspace", "net", "env"]

    # Exercise the example extension in a real rio.Session.
    project = tmp_path / "proj"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n", encoding="utf-8")
    (project / ".git").mkdir()
    (project / ".git" / "config").write_text("secret\n", encoding="utf-8")

    rt = ExtensionRuntime()
    rt.load_path(ext_path)
    with rio.Session(cwd=project, extensions=rt) as session:
        res = session.exec(
            'assert open("app.py").read() == "x = 1\\n"\n'
            'assert ".git/" not in open(".").read()\n'
            "try:\n"
            '    open(".git/config").read()\n'
            "    raise AssertionError('.git accessible')\n"
            "except PermissionError:\n"
            "    pass\n"
            'assert open("/env/RIO_SANDBOX").read() == "example"\n'
            "try:\n"
            '    open("/net/").read()\n'
            "    raise AssertionError('net accessible')\n"
            "except PermissionError:\n"
            "    pass\n"
            'print("example-ok")\n',
            timeout_s=10,
        )
        assert res.ok, res.text
        assert res.output.strip() == "example-ok"


def test_before_cmd_event_still_typed() -> None:
    ev = BeforeCmdEvent(command="ls", timeout_s=10)
    assert ev.command == "ls"
