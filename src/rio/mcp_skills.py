"""MCP Skills extension (``io.modelcontextprotocol/skills``, beta).

Serves local Agent Skills directories over MCP resources (`skill://` URIs) with
``skills/list``, ``skills/get``, ``resources/read``, and ``resources/directory/read``,
plus SHA-256 digest verification for client-side reads.
"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
DEFAULT_TTL_MS = 60_000
CACHE_SCOPE = "public"
_IGNORED_PARTS = frozenset({"__pycache__", ".git", ".DS_Store"})


class SkillResource(BaseModel):
    """One file entry in a skill manifest, with its SHA-256 digest and byte size."""

    uri: str
    digest: str
    size: int


class SkillEntry(BaseModel):
    """One published skill entry returned by ``skills/list`` and ``skills/get``."""

    uri: str
    frontmatter: dict[str, Any] = Field(default_factory=dict)
    resources: list[SkillResource] = Field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "frontmatter": dict(self.frontmatter),
            "resources": [r.model_dump() for r in self.resources],
        }


def sha256_digest(data: bytes) -> str:
    """Return ``sha256:<hex>`` for ``data``."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def verify_digest(data: bytes, expected: str) -> bool:
    """Verify ``data`` against an expected ``sha256:<hex>`` digest."""
    return sha256_digest(data) == expected


def parse_frontmatter(text: str) -> dict[str, Any]:
    """Parse simple ``---`` YAML frontmatter key/value pairs from ``SKILL.md``."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        return {}
    meta: dict[str, Any] = {}
    for raw in lines[1:end]:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            meta[key] = val
    return meta


def _mime_type(path: Path) -> str:
    if path.suffix.lower() == ".md":
        return "text/markdown"
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _is_within(child: Path, root: Path) -> bool:
    try:
        child.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


class SkillCatalog:
    """Read-only catalog of Agent Skills discovered under project skill directories."""

    def __init__(self, cwd: Path, roots: list[Path] | None = None) -> None:
        self.cwd = cwd.resolve()
        self.roots = (
            [r.resolve() for r in roots]
            if roots is not None
            else [self.cwd / ".agents" / "skills", self.cwd / ".claude" / "skills"]
        )

    def _scan(self) -> tuple[dict[str, SkillEntry], dict[str, Path], dict[str, Path]]:
        skills: dict[str, SkillEntry] = {}
        files: dict[str, Path] = {}
        dirs: dict[str, Path] = {}
        for root in self.roots:
            if not root.is_dir():
                continue
            for skill_md in sorted(root.rglob("SKILL.md")):
                if any(part in _IGNORED_PARTS for part in skill_md.relative_to(root).parts):
                    continue
                if not _is_within(skill_md, root):
                    continue
                skill_dir = skill_md.parent
                rel_dir = skill_dir.relative_to(root).as_posix()
                if not rel_dir or rel_dir == ".":
                    continue
                uri = f"skill://{rel_dir}/SKILL.md"
                if uri in skills:
                    continue
                raw_text = skill_md.read_text(encoding="utf-8", errors="replace")
                frontmatter = parse_frontmatter(raw_text)
                frontmatter.setdefault("name", skill_dir.name)
                frontmatter.setdefault("description", "")
                manifest: list[SkillResource] = []
                dirs[f"skill://{rel_dir}"] = skill_dir
                for item in sorted(skill_dir.rglob("*")):
                    rel_item = item.relative_to(skill_dir)
                    if any(part in _IGNORED_PARTS for part in rel_item.parts):
                        continue
                    if not _is_within(item, skill_dir):
                        continue
                    item_uri = f"skill://{rel_dir}/{rel_item.as_posix()}"
                    if item.is_dir():
                        dirs[item_uri] = item
                    elif item.is_file():
                        data = item.read_bytes()
                        files[item_uri] = item
                        manifest.append(
                            SkillResource(
                                uri=item_uri,
                                digest=sha256_digest(data),
                                size=len(data),
                            )
                        )
                skills[uri] = SkillEntry(uri=uri, frontmatter=frontmatter, resources=manifest)
        return skills, files, dirs

    def list_skills(self, cursor: str | None = None, page_size: int = 50) -> dict[str, Any]:
        skills, _, _ = self._scan()
        ordered = [skills[uri].to_wire() for uri in sorted(skills)]
        start = int(cursor) if cursor and cursor.isdigit() else 0
        page = ordered[start : start + page_size]
        result: dict[str, Any] = {
            "resultType": "complete",
            "skills": page,
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": CACHE_SCOPE,
        }
        if start + page_size < len(ordered):
            result["nextCursor"] = str(start + page_size)
        return result

    def get_skill(self, uri: str) -> dict[str, Any] | None:
        skills, _, _ = self._scan()
        entry = skills.get(uri)
        if entry is None:
            return None
        return {
            "resultType": "complete",
            "skill": entry.to_wire(),
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": CACHE_SCOPE,
        }

    def list_resources(self) -> list[dict[str, Any]]:
        skills, files, _ = self._scan()
        resources: list[dict[str, Any]] = []
        for uri in sorted(files):
            path = files[uri]
            item: dict[str, Any] = {
                "uri": uri,
                "name": path.name,
                "mimeType": _mime_type(path),
            }
            if uri in skills:
                fm = skills[uri].frontmatter
                item["name"] = str(fm.get("name", path.name))
                if fm.get("description"):
                    item["description"] = str(fm["description"])
            resources.append(item)
        return resources

    def read_resource(self, uri: str) -> dict[str, Any] | None:
        _, files, _ = self._scan()
        path = files.get(uri)
        if path is None or not path.is_file():
            return None
        data = path.read_bytes()
        mime = _mime_type(path)
        try:
            text = data.decode("utf-8")
            content: dict[str, Any] = {"uri": uri, "mimeType": mime, "text": text}
        except UnicodeDecodeError:
            content = {
                "uri": uri,
                "mimeType": mime,
                "blob": base64.b64encode(data).decode("ascii"),
            }
        return {
            "resultType": "complete",
            "contents": [content],
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": CACHE_SCOPE,
        }

    def read_directory(self, uri: str) -> dict[str, Any] | None:
        _, _, dirs = self._scan()
        normalized = uri.rstrip("/")
        directory = dirs.get(normalized)
        if directory is None or not directory.is_dir():
            return None
        children: list[dict[str, Any]] = []
        for child in sorted(directory.iterdir(), key=lambda p: p.name):
            if child.name in _IGNORED_PARTS or not _is_within(child, directory):
                continue
            child_uri = f"{normalized}/{child.name}"
            if child.is_dir():
                children.append(
                    {"uri": child_uri, "name": child.name, "mimeType": "inode/directory"}
                )
            elif child.is_file():
                children.append(
                    {"uri": child_uri, "name": child.name, "mimeType": _mime_type(child)}
                )
        return {
            "resultType": "complete",
            "resources": children,
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": CACHE_SCOPE,
        }
