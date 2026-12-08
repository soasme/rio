"""MCP Skills extension (``io.modelcontextprotocol/skills``, beta).

Serves local Agent Skills directories over MCP resources (`skill://` URIs) with
``skills/list``, ``skills/get``, ``resources/read``, and ``resources/directory/read``,
plus SHA-256 digest verification for client-side reads.
"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from rio._util import assert_no_symlink_escape

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
DEFAULT_TTL_MS = 60_000
CACHE_SCOPE = "public"
MAX_SKILL_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB per skill resource
MAX_SKILL_SCAN_BYTES = 16 * 1024 * 1024  # 16 MiB total manifest scan
MAX_SKILL_FILES = 1000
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
    if child.is_symlink():
        return False
    try:
        child.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _read_bounded_bytes(path: Path, limit: int = MAX_SKILL_FILE_BYTES) -> bytes | None:
    if path.is_symlink():
        return None
    try:
        st = path.lstat()
    except OSError:
        return None
    if st.st_size > limit:
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return data if len(data) <= limit else None


class SkillCatalog:
    """Read-only catalog of Agent Skills discovered under project skill directories."""

    def __init__(self, cwd: Path, roots: list[Path] | None = None) -> None:
        self.cwd = cwd.resolve()
        self._explicit_roots = roots is not None
        self.roots = (
            [r.resolve() for r in roots]
            if roots is not None
            else [self.cwd / ".agents" / "skills", self.cwd / ".claude" / "skills"]
        )

    def _safe_roots(self) -> list[Path]:
        safe: list[Path] = []
        for root in self.roots:
            if not self._explicit_roots:
                try:
                    assert_no_symlink_escape(root, self.cwd)
                except OSError:
                    continue
            if root.is_symlink() or not root.is_dir():
                continue
            safe.append(root.resolve())
        return safe

    def _index(
        self,
    ) -> tuple[
        dict[str, tuple[str, Path, list[tuple[str, Path]]]],
        dict[str, Path],
        dict[str, Path],
    ]:
        """Walk skill directories without reading or hashing file contents."""
        skill_specs: dict[str, tuple[str, Path, list[tuple[str, Path]]]] = {}
        files: dict[str, Path] = {}
        dirs: dict[str, Path] = {}
        file_count = 0

        for root in self._safe_roots():
            skill_mds: list[Path] = []
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                cur = Path(dirpath)
                dirnames[:] = [
                    d
                    for d in sorted(dirnames)
                    if d not in _IGNORED_PARTS and not (cur / d).is_symlink()
                ]
                if "SKILL.md" in filenames:
                    candidate = cur / "SKILL.md"
                    if _is_within(candidate, root):
                        skill_mds.append(candidate)

            for skill_md in sorted(skill_mds):
                skill_dir = skill_md.parent
                rel_dir = skill_dir.relative_to(root).as_posix()
                if not rel_dir or rel_dir == ".":
                    continue
                uri = f"skill://{rel_dir}/SKILL.md"
                if uri in skill_specs:
                    continue
                dirs[f"skill://{rel_dir}"] = skill_dir
                skill_files: list[tuple[str, Path]] = []
                for dirpath, dirnames, filenames in os.walk(skill_dir, followlinks=False):
                    cur = Path(dirpath)
                    dirnames[:] = [
                        d
                        for d in sorted(dirnames)
                        if d not in _IGNORED_PARTS and not (cur / d).is_symlink()
                    ]
                    for d in dirnames:
                        sub = cur / d
                        if _is_within(sub, skill_dir):
                            dirs[f"skill://{rel_dir}/{sub.relative_to(skill_dir).as_posix()}"] = sub
                    for fname in sorted(filenames):
                        if fname in _IGNORED_PARTS:
                            continue
                        if file_count >= MAX_SKILL_FILES:
                            break
                        item = cur / fname
                        if not _is_within(item, skill_dir) or not item.is_file():
                            continue
                        item_uri = f"skill://{rel_dir}/{item.relative_to(skill_dir).as_posix()}"
                        files[item_uri] = item
                        skill_files.append((item_uri, item))
                        file_count += 1
                skill_specs[uri] = (rel_dir, skill_md, skill_files)
        return skill_specs, files, dirs

    def _build_entry(
        self,
        uri: str,
        skill_md: Path,
        skill_files: list[tuple[str, Path]],
        *,
        budget: list[int],
    ) -> SkillEntry:
        raw_md = _read_bounded_bytes(skill_md)
        raw_text = raw_md.decode("utf-8", errors="replace") if raw_md is not None else ""
        frontmatter = parse_frontmatter(raw_text)
        frontmatter.setdefault("name", skill_md.parent.name)
        frontmatter.setdefault("description", "")
        manifest: list[SkillResource] = []
        for item_uri, item in skill_files:
            if budget[0] <= 0:
                break
            data = _read_bounded_bytes(item, min(MAX_SKILL_FILE_BYTES, budget[0]))
            if data is None:
                continue
            budget[0] -= len(data)
            manifest.append(
                SkillResource(uri=item_uri, digest=sha256_digest(data), size=len(data))
            )
        return SkillEntry(uri=uri, frontmatter=frontmatter, resources=manifest)

    def list_skills(self, cursor: str | None = None, page_size: int = 50) -> dict[str, Any]:
        specs, _, _ = self._index()
        budget = [MAX_SKILL_SCAN_BYTES]
        ordered = [
            self._build_entry(uri, specs[uri][1], specs[uri][2], budget=budget).to_wire()
            for uri in sorted(specs)
        ]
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
        specs, _, _ = self._index()
        spec = specs.get(uri)
        if spec is None:
            return None
        entry = self._build_entry(uri, spec[1], spec[2], budget=[MAX_SKILL_SCAN_BYTES])
        return {
            "resultType": "complete",
            "skill": entry.to_wire(),
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": CACHE_SCOPE,
        }

    def list_resources(self) -> list[dict[str, Any]]:
        specs, files, _ = self._index()
        resources: list[dict[str, Any]] = []
        for uri in sorted(files):
            path = files[uri]
            item: dict[str, Any] = {
                "uri": uri,
                "name": path.name,
                "mimeType": _mime_type(path),
            }
            if uri in specs:
                raw_md = _read_bounded_bytes(specs[uri][1])
                fm = parse_frontmatter(
                    raw_md.decode("utf-8", errors="replace") if raw_md is not None else ""
                )
                item["name"] = str(fm.get("name", path.parent.name))
                if fm.get("description"):
                    item["description"] = str(fm["description"])
            resources.append(item)
        return resources

    def read_resource(self, uri: str) -> dict[str, Any] | None:
        _, files, _ = self._index()
        path = files.get(uri)
        if path is None or path.is_symlink() or not path.is_file():
            return None
        data = _read_bounded_bytes(path)
        if data is None:
            return None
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
        _, _, dirs = self._index()
        normalized = uri.rstrip("/")
        directory = dirs.get(normalized)
        if directory is None or directory.is_symlink() or not directory.is_dir():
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
