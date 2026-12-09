"""Open Agent File System (OAFS v1) conformance tests (pure Plan 9 root `/`)."""

from __future__ import annotations

import json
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
from rio.vfs import OAFS_ROOTS, OAFS_VERSION, RioVfs


def test_oafs_root_index_and_manifest(tmp_path: Path) -> None:
    out = tools.run_code(
        'root = open("/").read()\n'
        'assert "OAFS v1" in root\n'
        'assert "/rio" not in root\n'
        'for ns in ("fs", "dev", "env", "cmd", "proc", "net", "srv", "mnt", "doc"):\n'
        '    assert f"/{ns}/" in root, ns\n'
        'mnt = open("/mnt/").read()\n'
        'for sub in ("mcp", "skills", "inbox"):\n'
        '    assert f"/mnt/{sub}/" in mnt, sub\n'
        'raw = open("/srv/oafs").read()\n'
        "print(raw.strip())\n",
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert "[exit 0," in out
    body = out.rsplit("\n[exit 0,", 1)[0]
    manifest = json.loads(body)
    assert manifest["protocol"] == "oafs"
    assert manifest["version"] == OAFS_VERSION == 1
    assert manifest["implementation"]["name"] == "rio"
    assert manifest["root"] == "/"
    assert "core" in manifest["profiles"]
    assert "net" in manifest["profiles"]
    assert manifest["namespaces"] == list(OAFS_ROOTS)
    assert {"mcp", "skills", "inbox"}.issubset(set(manifest["mounts"]))
    assert manifest["limits"]["max_output_bytes"] > 0
    assert manifest["limits"]["max_net_conns"] > 0


def test_oafs_dev_devices_and_permissions(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    out = tools.run_code(
        'devs = open("/dev/").read().splitlines()\n'
        'assert devs == ["null", "osversion", "pid", "random", "sysname", "time", "user", "wd"]\n'
        'assert open("/dev/null").read() == ""\n'
        'with open("/dev/null", "w") as f:\n'
        '    f.write("discarded")\n'
        'with open("/dev/null", "r+") as f:\n'
        '    f.write("discarded")\n'
        '    assert f.read() == ""\n'
        'tparts = open("/dev/time").read().strip().split()\n'
        'assert len(tparts) == 4 and tparts[0].isdigit() and tparts[3].endswith("Z")\n'
        'r1 = open("/dev/random").read().strip()\n'
        'r2 = open("/dev/random").read().strip()\n'
        "assert len(r1) == 64 and len(r2) == 64 and r1 != r2\n"
        'assert open("/dev/pid").read().strip().isdigit()\n'
        'assert len(open("/dev/user").read().strip()) > 0\n'
        'assert len(open("/dev/sysname").read().strip().split()) == 2\n'
        'assert open("/dev/osversion").read().startswith("OAFS/1 rio/")\n'
        'wd = open("/dev/wd").read().strip()\n'
        'print("WD=" + wd)\n'
        'for ro in ("time", "random", "pid", "user", "sysname", "wd", "osversion"):\n'
        "    try:\n"
        '        with open("/dev/" + ro, "w") as f:\n'
        '            f.write("x")\n'
        '        raise AssertionError("expected PermissionError for " + ro)\n'
        "    except PermissionError:\n"
        "        pass\n"
        "try:\n"
        '    open("/dev/nope").read()\n'
        '    raise AssertionError("expected FileNotFoundError")\n'
        "except FileNotFoundError:\n"
        "    pass\n",
        5,
        proj,
        tmp_path / "o.txt",
    )
    assert f"WD={proj.resolve()}\n[exit 0," in out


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


def test_oafs_srv_registry_maps_all_active_services(tmp_path: Path) -> None:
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
        listing = vfs.read("/srv/").splitlines()
        assert "oafs" in listing
        assert "mcp/docs" in listing
        assert "ext/ping" in listing
        assert "vfs/memo" in listing
        assert "peer/run-1" in listing
        assert "mount: /mnt/mcp/docs/" in vfs.read("/srv/mcp/docs")
        assert "mount: /mnt/ext/ping" in vfs.read("/srv/ext/ping")
        assert "mount: /mnt/memo/" in vfs.read("/srv/vfs/memo")
        assert "mount: /mnt/inbox" in vfs.read("/srv/peer/run-1")
        manifest = json.loads(vfs.read("/srv/oafs"))
        assert "ext" in manifest["mounts"]
        assert "memo" in manifest["mounts"]
        assert "/mnt/ext/" in vfs.read("/mnt/")
        assert "/mnt/memo/" in vfs.read("/mnt/")
        with pytest.raises(PermissionError):
            vfs.exec_write("/srv/oafs", "{}")
        with pytest.raises(FileNotFoundError):
            vfs.read("/srv/missing")
    finally:
        inbox.close()
        cmd_mgr.close()
        client.close()


def test_oafs_spec_readable_via_doc_mount(tmp_path: Path) -> None:
    out = tools.run_code(
        'spec = open("/doc/oafs").read()\n'
        'assert "# Open Agent File System (OAFS v1)" in spec\n'
        'assert "Conformance Checklist" in spec\n'
        'assert "/rio/" not in spec\n'
        'print("SPEC_LEN=" + str(len(spec)))\n',
        5,
        tmp_path,
        tmp_path / "o.txt",
    )
    assert out.startswith("SPEC_LEN=")
    assert "[exit 0," in out


def test_oafs_reserved_namespaces_protected() -> None:
    rt = ExtensionRuntime()
    api = ExtensionAPI(rt, "probe")
    for ns in ("dev", "env", "srv", "mnt", "doc"):
        assert ns in RESERVED_VFS_NAMESPACES
        with pytest.raises(Exception, match="reserved"):
            api.register_vfs(ns, description="bad", read=lambda rest, sl, ctx: "")


def test_oafs_system_prompt_is_lean_plan9(tmp_path: Path) -> None:
    run = agents.Run(task="solve it", cwd=tmp_path, home=tmp_path / "h")
    prompt = run.system
    assert "Plan 9" in prompt
    assert "OAFS" in prompt
    assert 'open("/").read()' in prompt
    assert "/rio" not in prompt
    assert len(agents.PROMPT) < 550
