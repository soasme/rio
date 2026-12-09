"""The OAFS tree is readable as standard MCP resources (``oafs:///<path>``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from rio import mcp


def _rpc(server: mcp.Server, method: str, **params: Any) -> dict[str, Any]:
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert reply is not None
    return reply


def test_oafs_tree_is_exposed_as_mcp_resources(tmp_path: Path) -> None:
    server = mcp.Server(tmp_path, tmp_path / "out", servers={})
    try:
        listed = _rpc(server, "resources/list")["result"]["resources"]
        assert listed[0]["uri"] == "oafs:///"
        templates = _rpc(server, "resources/templates/list")["result"]["resourceTemplates"]
        assert templates[0]["uriTemplate"] == "oafs:///{+path}"

        root = _rpc(server, "resources/read", uri="oafs:///")["result"]["contents"][0]
        assert "OAFS v1" in root["text"]

        manifest = _rpc(server, "resources/read", uri="oafs:///srv/oafs")["result"]["contents"][0]
        assert manifest["mimeType"] == "application/json"
        assert json.loads(manifest["text"])["protocol"] == "oafs"

        call = {"code": 'f = open("/cmd", "r+"); f.write("echo hi"); print(f.read())'}
        _rpc(server, "tools/call", name="python", arguments=call)
        wait = _rpc(server, "resources/read", uri="oafs:///cmd/0001/wait")["result"]
        assert wait["contents"][0]["text"].startswith("hi\n")

        assert _rpc(server, "resources/read", uri="oafs:///nope")["error"]["code"] == -32002
        assert _rpc(server, "resources/read", uri="oafs:///fs/../..")["error"]["code"] == -32602
    finally:
        server.close()
