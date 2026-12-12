"""Open Agent File System conformance tests (Plan 9-aligned root `/`)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from rio import agents, tools
from rio.cmd import CmdManager
from rio.extensions import (
    RESERVED_VFS_NAMESPACES,
    ExtensionAPI,
    ExtensionContext,
    ExtensionRuntime,
)
from rio.inbox import EventInbox
from rio.mcp_client import McpClient, McpServerConfig
from rio.shellenv import EnvPolicy
from rio.vfs import OAFS_ROOTS, RioVfs


def test_oafs_root_and_mnt_list_names_only(tmp_path: Path) -> None:
    out = tools.run_code(
        'assert open("/").read() == "dev/\\nenv/\\ncmd/\\nnet/\\nmnt/\\ntmp/\\n"\n'
        'assert open("/mnt/").read() == "mcp/\\nskills/\\ninbox\\n"\n'
        'assert open("/net/").read() == "cs\\ndns\\ntcp/\\nudp/\\n"\n'
        'for gone in ("/fs/", "/proc/", "/srv/oafs", "/doc/oafs", "/net/tls/clone"):\n'
        "    try:\n"
        "        open(gone).read()\n"
        '        raise AssertionError("expected missing: " + gone)\n'
        "    except (FileNotFoundError, PermissionError):\n"
        "        pass\n"
        'print("ROOT_OK")\n',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("ROOT_OK\n[exit 0, "), out
    assert OAFS_ROOTS == ("dev", "env", "cmd", "net", "mnt")


def test_oafs_dev_devices_and_permissions(tmp_path: Path) -> None:
    out = tools.run_code(
        'devs = open("/dev/").read().splitlines()\n'
        'assert devs == ["null", "pid", "random", "sysname", "time", "user"], devs\n'
        'assert open("/dev/null").read() == ""\n'
        'with open("/dev/null", "w") as f:\n'
        '    f.write("discarded")\n'
        'with open("/dev/null", "r+") as f:\n'
        '    f.write("discarded")\n'
        '    assert f.read() == ""\n'
        'tparts = open("/dev/time").read().split()\n'
        "assert len(tparts) == 4 and all(p.isdigit() for p in tparts)\n"
        'assert tparts[3] == "1000000000"\n'
        'r1 = open("/dev/random").read().strip()\n'
        'r2 = open("/dev/random").read().strip()\n'
        "assert len(r1) == 64 and len(r2) == 64 and r1 != r2\n"
        'assert open("/dev/pid").read().strip().isdigit()\n'
        'assert len(open("/dev/user").read().strip()) > 0\n'
        'assert open("/dev/sysname").read().endswith("\\n")\n'
        'for ro in ("time", "random", "pid", "user", "sysname"):\n'
        "    try:\n"
        '        with open("/dev/" + ro, "w") as f:\n'
        '            f.write("x")\n'
        '        raise AssertionError("expected PermissionError for " + ro)\n'
        "    except PermissionError as e:\n"
        '        assert str(e) == "Permission denied: /dev/" + ro, str(e)\n'
        'for gone in ("nope", "wd", "osversion"):\n'
        "    try:\n"
        '        open("/dev/" + gone).read()\n'
        '        raise AssertionError("expected FileNotFoundError")\n'
        "    except FileNotFoundError:\n"
        "        pass\n"
        'print("DEV_OK")\n',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("DEV_OK\n[exit 0,"), out


def test_oafs_env_is_readonly_and_scrubbed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RIO_OAFS_SAFE", "visible-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-value")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-secret-token")
    monkeypatch.setenv("MY_APP_SECRET", "top-secret")

    out = tools.run_code(
        'names = open("/env/").read().splitlines()\n'
        'assert "RIO_OAFS_SAFE" in names\n'
        'assert "ANTHROPIC_API_KEY" not in names\n'
        'assert "GITHUB_TOKEN" not in names\n'
        'assert "MY_APP_SECRET" not in names\n'
        'assert open("/env/RIO_OAFS_SAFE").read() == "visible-value"\n'
        'for hidden in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "MY_APP_SECRET"):\n'
        "    try:\n"
        '        open("/env/" + hidden).read()\n'
        '        raise AssertionError("secret leaked: " + hidden)\n'
        "    except FileNotFoundError:\n"
        "        pass\n"
        "try:\n"
        '    with open("/env/RIO_OAFS_SAFE", "w") as f:\n'
        '        f.write("poison")\n'
        '    raise AssertionError("expected PermissionError")\n'
        "except PermissionError:\n"
        "    pass\n"
        'print("ENV_OK")\n',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("ENV_OK\n[exit 0, ")


def test_oafs_mnt_lists_extension_mounts(tmp_path: Path) -> None:
    ext_file = tmp_path / "myext.py"
    ext_file.write_text(
        "from rio.extensions import ToolDefinition\n"
        "def setup(rio):\n"
        "    rio.register_tool(ToolDefinition(\n"
        "        name='ping',\n"
        "        description='Ping',\n"
        "        execute=lambda args, ctx: {'ok': True},\n"
        "    ))\n"
        "    rio.register_vfs(\n"
        "        'memo', description='Memo mount', read=lambda rest, sl, ctx: 'hi\\n'\n"
        "    )\n",
        encoding="utf-8",
    )
    ext_rt = ExtensionRuntime()
    ext_rt.load_paths([ext_file])
    ext_ctx = ExtensionContext(
        cwd=tmp_path,
        run_dir=tmp_path,
        run_id="run-1",
        mode="mcp",
        runtime=ext_rt,
    )
    inbox = EventInbox(tmp_path / "run-1", tmp_path, runs_root=tmp_path, register=True)
    client = McpClient({"docs": McpServerConfig(command=sys.executable, args=["-c", "pass"])})
    cmd_mgr = CmdManager(tmp_path, tmp_path / "out", env_policy=EnvPolicy())
    vfs = RioVfs(
        tmp_path,
        client,
        cmd_mgr,
        inbox=inbox,
        extensions=ext_rt,
        ext_ctx=ext_ctx,
    )
    try:
        assert vfs.read("/mnt/") == "mcp/\nskills/\ninbox\nscratch/\next/\nmemo/\n"
        assert vfs.read("/mnt/mcp/") == "docs/\n"
        assert vfs.read("/mnt/ext/") == "ping\n"
        assert vfs.read("/mnt/memo/x") == "hi\n"
        with pytest.raises(PermissionError, match="Permission denied: /mnt/inbox"):
            vfs.exec_write("/mnt/inbox", "hello")
        with pytest.raises(FileNotFoundError):
            vfs.read("/srv/")
    finally:
        inbox.close()
        cmd_mgr.close()
        client.close()


def test_oafs_reserved_namespaces_protected() -> None:
    rt = ExtensionRuntime()
    api = ExtensionAPI(rt, "probe")
    for ns in ("dev", "env", "cmd", "net", "mnt"):
        assert ns in RESERVED_VFS_NAMESPACES
        with pytest.raises(Exception, match="reserved"):
            api.register_vfs(ns, description="bad", read=lambda rest, sl, ctx: "")


def test_oafs_system_prompt_is_short_and_points_at_tool(tmp_path: Path) -> None:
    run = agents.Run(task="solve it", cwd=tmp_path, home=tmp_path / "h")
    prompt = run.system
    assert str(tmp_path) in prompt
    assert "python" in prompt
    assert "/rio" not in prompt
    assert len(agents.PROMPT) < 600
    assert "Plan 9" in tools.PYTHON["description"]
    assert "Reading a directory lists it" in tools.PYTHON["description"]
