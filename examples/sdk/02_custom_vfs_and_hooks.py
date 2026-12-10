"""Programmatic example: persistent OAFS v1 session with a custom /mnt/ VFS and tool."""

from __future__ import annotations

from typing import Any

import rio


def main() -> None:
    state = {"phase": "init"}
    rt = rio.ExtensionRuntime()

    def setup(api: rio.ExtensionAPI) -> None:
        def _write(_rest: list[str], body: str, _ctx: rio.ExtensionContext) -> str:
            state["phase"] = body.strip()
            return "ok\n"

        def _word_count(args: dict[str, Any], _ctx: rio.ExtensionContext) -> dict[str, int]:
            return {"words": len(str(args.get("text", "")).split())}

        api.register_vfs(
            "state",
            description="in-memory workflow state (/mnt/state/)",
            read=lambda _rest, _slash, _ctx: state["phase"] + "\n",
            write=_write,
        )
        api.register_tool(
            rio.ToolDefinition(
                name="word_count",
                description="Count words in text",
                input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
                execute=_word_count,
            )
        )

    rt.load_setup("custom", setup)

    with rio.Session(extensions=rt) as session:
        result = session.exec(
            'with open("/mnt/state/now", "w") as f:\n'
            '    f.write("verified")\n'
            'print("phase:", open("/mnt/state/now").read().strip())\n'
            'with open("/mnt/ext/word_count", "r+") as f:\n'
            '    f.write(repr({"text": "plan 9 open agent file system"}))\n'
            '    print("count:", eval(f.read()))\n',
            timeout_s=10,
        )
        print(result.text)


if __name__ == "__main__":
    main()
