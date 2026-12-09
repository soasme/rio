"""Programmatic example: persistent OAFS v1 session with a custom /mnt/ VFS and tool."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from rio import tools
from rio.cmd import CmdManager
from rio.extensions import ExtensionAPI, ExtensionContext, ExtensionRuntime, ToolDefinition
from rio.inbox import EventInbox
from rio.mcp_client import McpClient
from rio.net import NetManager
from rio.vfs import RioVfs


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="rio-sdk-") as tmp:
        run_dir = Path(tmp) / "run"
        cwd = Path.cwd()
        state = {"phase": "init"}

        rt = ExtensionRuntime()

        def setup(rio: ExtensionAPI) -> None:
            def _write(_rest: list[str], body: str, _ctx: ExtensionContext) -> str:
                state["phase"] = body.strip()
                return "ok\n"

            def _word_count(args: dict[str, Any], _ctx: ExtensionContext) -> dict[str, int]:
                return {"words": len(str(args.get("text", "")).split())}

            rio.register_vfs(
                "state",
                description="in-memory workflow state (/mnt/state/)",
                read=lambda _rest, _slash, _ctx: state["phase"] + "\n",
                write=_write,
            )
            rio.register_tool(
                ToolDefinition(
                    name="word_count",
                    description="Count words in text",
                    input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
                    execute=_word_count,
                )
            )

        rt.load_setup("custom", setup)
        ctx = ExtensionContext(
            cwd=cwd, run_dir=run_dir, run_id=run_dir.name, mode="mcp", runtime=rt
        )
        client = McpClient({})
        cmds = CmdManager(cwd, run_dir / "out", extensions=rt, ext_ctx=ctx)
        nets = NetManager()
        inbox = EventInbox(run_dir, cwd, register=False)
        vfs = RioVfs(cwd, client, cmds, inbox=inbox, extensions=rt, ext_ctx=ctx, net_manager=nets)
        try:
            out = tools.run_code(
                'with open("/mnt/state/now", "w") as f:\n'
                '    f.write("verified")\n'
                'print("phase:", open("/mnt/state/now").read().strip())\n'
                'with open("/mnt/ext/word_count", "r+") as f:\n'
                '    f.write(repr({"text": "plan 9 open agent file system"}))\n'
                '    print("count:", eval(f.read()))\n',
                timeout=10,
                cwd=cwd,
                out=run_dir / "out" / "0001.txt",
                vfs=vfs,
            )
            print(out)
        finally:
            nets.close()
            cmds.close()
            client.close()
            inbox.close()


if __name__ == "__main__":
    main()
