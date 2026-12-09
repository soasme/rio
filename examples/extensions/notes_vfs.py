"""Example Rio extension: shared scratchpad at /mnt/notes/ plus a codemode tool.

Load with:
    rio run -e examples/extensions/notes_vfs.py "Track key findings in /mnt/notes/"
"""

from __future__ import annotations

from typing import Any

from rio.extensions import ExtensionAPI, ExtensionContext, ToolAnnotations, ToolDefinition


def setup(rio: ExtensionAPI) -> None:
    notes: dict[str, str] = {}

    def read_notes(parts: list[str], _trailing_slash: bool, _ctx: ExtensionContext) -> str:
        if not parts:
            return "\n".join(sorted(notes)) + ("\n" if notes else "(no notes)\n")
        key = "/".join(parts)
        if key not in notes:
            raise FileNotFoundError(f"Unknown note: /mnt/notes/{key}")
        return notes[key]

    def write_notes(parts: list[str], payload: str, ctx: ExtensionContext) -> str:
        key = "/".join(parts) or "default"
        notes[key] = payload
        ctx.append_entry("note_saved", {"key": key}, extension="notes_vfs")
        return f"saved {key}\n"

    def count_notes(_args: dict[str, Any], _ctx: ExtensionContext) -> dict[str, int]:
        return {"count": len(notes)}

    rio.register_vfs(
        "notes",
        description="scratch notes shared across python calls (/mnt/notes/<key>)",
        read=read_notes,
        write=write_notes,
    )
    rio.register_tool(
        ToolDefinition(
            name="count_notes",
            description="Return the number of saved notes",
            input_schema={"type": "object", "properties": {}},
            execute=count_notes,
            exposure="codemode",
            annotations=ToolAnnotations(read_only_hint=True),
        )
    )
