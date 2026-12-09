"""MCP Skills server catalog and client verification against SEP-2640."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from rio import mcp_skills
from rio.mcp_client import McpClient, McpClientError
from rio.mcp_skills import SkillCatalog, parse_frontmatter, sha256_digest

MIB = 1024 * 1024


def _skill(root: Path, name: str, files: dict[str, int] | None = None) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody\n")
    for rel, size in (files or {}).items():
        path = d / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as fh:
            fh.truncate(size)
    return d


def _listed(catalog: SkillCatalog) -> dict[str, dict[str, Any]]:
    return {s["uri"]: s for s in catalog.list_skills(page_size=100)["skills"]}


def test_limits_apply_per_skill_and_oversized_skills_are_omitted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "skills"
    _skill(root, "a-big", {f"f{i}.bin": int(1.9 * MIB) for i in range(5)})
    _skill(root, "b-big", {f"f{i}.bin": int(1.9 * MIB) for i in range(5)})
    _skill(root, "c-huge", {f"f{i}.bin": int(1.9 * MIB) for i in range(9)})
    _skill(root, "d-many", {f"f{i}.txt": 0 for i in range(512)})
    _skill(root, "e-last", {"note.md": 3})
    catalog = SkillCatalog(tmp_path, roots=[root])

    with caplog.at_level(logging.WARNING, logger="rio.mcp_skills"):
        listed = _listed(catalog)
    assert sorted(listed) == [
        "skill://a-big/SKILL.md",
        "skill://b-big/SKILL.md",
        "skill://e-last/SKILL.md",
    ]
    assert len(listed["skill://b-big/SKILL.md"]["resources"]) == 6
    assert len(listed["skill://e-last/SKILL.md"]["resources"]) == 2
    assert "c-huge" in caplog.text and "d-many" in caplog.text
    assert catalog.get_skill("skill://c-huge/SKILL.md") is None
    assert catalog.read_resource("skill://d-many/SKILL.md") is None
    assert not any("c-huge" in r["uri"] for r in catalog.list_resources())


def test_frontmatter_is_served_verbatim() -> None:
    text = (
        "---\n"
        "name: pdf\n"
        "description: >\n"
        "  Extract text\n"
        "  from PDFs.\n"
        "allowed-tools:\n"
        "  - Bash(pdftotext:*)\n"
        "  - Read\n"
        "tags: [pdf, 'text: extraction']\n"
        "notes: |-\n"
        "  line one\n"
        "    indented\n"
        "metadata:\n"
        '  version: "1.0"\n'
        "  stable: true\n"
        "---\n"
        "body\n"
    )
    assert parse_frontmatter(text) == {
        "name": "pdf",
        "description": "Extract text from PDFs.\n",
        "allowed-tools": ["Bash(pdftotext:*)", "Read"],
        "tags": ["pdf", "text: extraction"],
        "notes": "line one\n  indented",
        "metadata": {"version": "1.0", "stable": True},
    }


@pytest.mark.parametrize(
    "body",
    [
        "name: x\ndescription: a: b\n",  # ambiguous mapping in a scalar
        "name: x\ndescription: &anchor d\n",  # anchors
        "name: x\ndescription: d\n  continued\n",  # multi-line plain scalar
        "name: x\ndescription: d\nmeta: {a: 1}\n",  # flow mapping
        "name: x\ndescription: |2\n   d\n",  # explicit indentation indicator
        "name: x\n",  # missing description
        "description: d\n",  # missing name
    ],
)
def test_unsupported_or_incomplete_frontmatter_omits_skill(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, body: str
) -> None:
    root = tmp_path / "skills"
    (root / "x").mkdir(parents=True)
    (root / "x" / "SKILL.md").write_text(f"---\n{body}---\nbody\n")
    catalog = SkillCatalog(tmp_path, roots=[root])
    with caplog.at_level(logging.WARNING, logger="rio.mcp_skills"):
        assert catalog.list_skills()["skills"] == []
    assert "skill://x/SKILL.md omitted" in caplog.text


def test_index_rehashes_only_changed_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "skills"
    _skill(root, "a", {"x.md": 4})
    _skill(root, "b", {"y.md": 4})
    calls: list[bytes] = []

    def counting(data: bytes) -> str:
        calls.append(data)
        return sha256_digest(data)

    monkeypatch.setattr(mcp_skills, "sha256_digest", counting)
    catalog = SkillCatalog(tmp_path, roots=[root])
    catalog.list_skills()
    assert len(calls) == 4
    catalog.list_skills()
    catalog.get_skill("skill://a/SKILL.md")
    assert catalog.read_resource("skill://a/x.md") is not None
    assert len(calls) == 4

    path = root / "b" / "y.md"
    path.write_bytes(b"changed")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    listed = _listed(catalog)
    assert len(calls) == 6  # only skill b is rehashed
    assert {"uri": "skill://b/y.md", "digest": sha256_digest(b"changed"), "size": 7} in listed[
        "skill://b/SKILL.md"
    ]["resources"]


class _FakeConn:
    def __init__(self, manifest: list[dict[str, Any]], text: str) -> None:
        self.manifest = manifest
        self.text = text

    def supports_skills(self) -> bool:
        return True

    def list_skills(self) -> list[dict[str, Any]]:
        return [{"uri": "skill://s/SKILL.md", "frontmatter": {}, "resources": self.manifest}]

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "skills/get":
            return {"skill": self.list_skills()[0]}
        return {"contents": [{"uri": params["uri"], "text": self.text}]}


def _client(monkeypatch: pytest.MonkeyPatch, conn: _FakeConn) -> McpClient:
    client = McpClient({})
    monkeypatch.setattr(client, "_connect", lambda name: conn)
    return client


def test_client_rejects_size_mismatch_even_when_digest_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "---\nname: s\n---\n"
    uri = "skill://s/SKILL.md"
    good = {"uri": uri, "digest": sha256_digest(text.encode()), "size": len(text)}
    assert _client(monkeypatch, _FakeConn([good], text)).read_skill("srv", uri) == text

    wrong = {**good, "size": len(text) + 1}
    with pytest.raises(McpClientError, match="size mismatch"):
        _client(monkeypatch, _FakeConn([wrong], text)).read_skill("srv", uri)

    no_size = {"uri": uri, "digest": good["digest"]}
    with pytest.raises(McpClientError, match="missing SHA-256 digest or size"):
        _client(monkeypatch, _FakeConn([no_size], text)).read_skill("srv", uri)
