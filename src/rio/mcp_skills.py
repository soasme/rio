"""MCP Skills extension (``io.modelcontextprotocol/skills``, beta).

Serves local Agent Skills directories over MCP resources (`skill://` URIs) with
``skills/list``, ``skills/get``, ``resources/read``, and ``resources/directory/read``,
plus SHA-256 digest verification for client-side reads.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rio._util import assert_no_symlink_escape

SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
DEFAULT_TTL_MS = 60_000
CACHE_SCOPE = "public"
MAX_SKILL_FILES = 512  # resources per skill, SKILL.md included
MAX_SKILL_BYTES = 16 * 1024 * 1024  # total file size per skill
_IGNORED_PARTS = frozenset({"__pycache__", ".git", ".DS_Store"})

log = logging.getLogger(__name__)


@dataclass
class SkillResource:
    """One file entry in a skill manifest, with its SHA-256 digest and byte size."""

    uri: str
    digest: str
    size: int


@dataclass
class SkillEntry:
    """One published skill entry returned by ``skills/list`` and ``skills/get``."""

    uri: str
    frontmatter: dict[str, Any] = field(default_factory=dict)
    resources: list[SkillResource] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        return {
            "uri": self.uri,
            "frontmatter": dict(self.frontmatter),
            "resources": [asdict(r) for r in self.resources],
        }


def sha256_digest(data: bytes) -> str:
    """Return ``sha256:<hex>`` for ``data``."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def verify_digest(data: bytes, expected: str) -> bool:
    """Verify ``data`` against an expected ``sha256:<hex>`` digest."""
    return sha256_digest(data) == expected


class FrontmatterError(ValueError):
    """``SKILL.md`` frontmatter is missing or outside the supported YAML subset."""


_KEY_RE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_.\-]*):(?:[ ]+(.*))?$")
_BLOCK_RE = re.compile(r"([|>])([+-]?)(?:[ ]+#.*)?$")
_INT_RE = re.compile(r"[-+]?[0-9]+$")
_FLOAT_RE = re.compile(r"[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?$")
_BAD_PLAIN_START = tuple("&*!{}[]|>@`%?,\"'")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _plain(text: str) -> Any:
    """Resolve a plain scalar with the YAML 1.2 core schema."""
    if " #" in text:
        text = text[: text.index(" #")].rstrip()
    if not text or text in ("~", "null", "Null", "NULL"):
        return None
    if text.startswith(_BAD_PLAIN_START) or text.startswith("- ") or ": " in text:
        raise FrontmatterError(f"unsupported YAML scalar: {text!r}")
    if text.endswith(":"):
        raise FrontmatterError(f"unsupported YAML scalar: {text!r}")
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if _INT_RE.match(text):
        return int(text)
    if _FLOAT_RE.match(text):
        return float(text)
    return text


def _quoted(text: str) -> tuple[str, str]:
    """Parse a leading quoted scalar; return it and the remaining text."""
    if text[0] == "'":
        out: list[str] = []
        i = 1
        while i < len(text):
            if text[i] == "'":
                if text[i + 1 : i + 2] == "'":
                    out.append("'")
                    i += 2
                    continue
                return "".join(out), text[i + 1 :]
            out.append(text[i])
            i += 1
    else:
        i = 1
        while i < len(text):
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == '"':
                try:
                    return json.loads(text[: i + 1], strict=False), text[i + 1 :]
                except ValueError:
                    break
            i += 1
    raise FrontmatterError(f"unsupported quoted scalar: {text!r}")


def _scalar(text: str) -> Any:
    if text[:1] in ("'", '"'):
        value, rest = _quoted(text)
        if rest.strip() and not rest.lstrip().startswith("#"):
            raise FrontmatterError(f"unexpected text after quoted scalar: {text!r}")
        return value
    return _plain(text)


def _flow_list(text: str) -> list[Any]:
    body = text[1:]
    items: list[Any] = []
    while True:
        body = body.lstrip()
        if body.startswith("]"):
            break
        if body[:1] in ("'", '"'):
            value, body = _quoted(body)
            items.append(value)
        else:
            ends = [i for i in (body.find(","), body.find("]")) if i >= 0]
            end = min(ends, default=-1)
            item = body[:end].strip() if end >= 0 else ""
            if not item or any(c in item for c in "[]{}#"):
                raise FrontmatterError(f"unsupported flow list: {text!r}")
            items.append(_plain(item))
            body = body[end:]
        body = body.lstrip()
        if body.startswith(","):
            body = body[1:]
        elif not body.startswith("]"):
            raise FrontmatterError(f"unsupported flow list: {text!r}")
    rest = body[1:].strip()
    if rest and not rest.startswith("#"):
        raise FrontmatterError(f"unexpected text after flow list: {text!r}")
    return items


def _block_scalar(style: str, chomp: str, lines: list[str], parent: int) -> tuple[str, int]:
    """Parse a ``|``/``>`` block scalar body; return the value and lines consumed."""
    n = 0
    while n < len(lines) and (not lines[n].strip() or _indent(lines[n]) > parent):
        n += 1
    body = lines[:n]
    while n and not lines[n - 1].strip():  # trailing blank lines belong to the parent
        n -= 1
    content = [line for line in body if line.strip()]
    indent = _indent(content[0]) if content else parent + 1
    if any(_indent(line) < indent for line in content):
        raise FrontmatterError("block scalar line is less indented than its first line")
    rows = [line[indent:] if line.strip() else "" for line in body]
    trailing = 0
    while rows and rows[-1] == "":
        rows.pop()
        trailing += 1
    if style == "|":
        text = "\n".join(rows)
    else:
        if any(row[:1] == " " for row in rows):
            raise FrontmatterError("more-indented lines in folded scalar are unsupported")
        lead = 0
        while lead < len(rows) and not rows[lead]:
            lead += 1
        text, blanks = "\n" * lead + (rows[lead] if lead < len(rows) else ""), 0
        for row in rows[lead + 1 :]:
            if not row:
                blanks += 1
                continue
            text += ("\n" * blanks if blanks else " ") + row
            blanks = 0
    if not rows:
        return ("\n" * trailing if chomp == "+" else ""), n
    if chomp == "-":
        return text, n
    if chomp == "+":
        return text + "\n" + "\n" * trailing, n
    return text + "\n", n


def _mapping(lines: list[str], indent: int) -> tuple[dict[str, Any], int]:
    """Parse a block mapping at ``indent``; return it and lines consumed."""
    out: dict[str, Any] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if "\t" in line[: _indent(line) + 1]:
            raise FrontmatterError("tabs in indentation are unsupported")
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if _indent(line) < indent:
            break
        match = _KEY_RE.match(line[indent:]) if _indent(line) == indent else None
        if match is None:
            raise FrontmatterError(f"unsupported YAML line: {line!r}")
        key, raw = match.group(1), (match.group(2) or "").strip()
        if key in out:
            raise FrontmatterError(f"duplicate key: {key!r}")
        i += 1
        block = _BLOCK_RE.match(raw)
        if block:
            out[key], used = _block_scalar(block.group(1), block.group(2), lines[i:], indent)
            i += used
        elif raw.startswith("["):
            out[key] = _flow_list(raw)
        elif raw and not raw.startswith("#"):
            out[key] = _scalar(raw)
        else:
            j = i
            while j < len(lines) and (not lines[j].strip() or lines[j].lstrip().startswith("#")):
                j += 1
            nxt = lines[j] if j < len(lines) else ""
            child = _indent(nxt)
            if nxt.strip() and nxt.lstrip().startswith("- ") and child >= indent:
                items: list[Any] = []
                while j < len(lines):
                    row = lines[j]
                    if not row.strip() or row.lstrip().startswith("#"):
                        j += 1
                        continue
                    if _indent(row) != child or not row.lstrip().startswith("- "):
                        break
                    items.append(_scalar(row.strip()[2:].strip()))
                    j += 1
                out[key], i = items, j
            elif nxt.strip() and child > indent:
                out[key], used = _mapping(lines[j:], child)
                i = j + used
            else:
                out[key] = None
    return out, i


def parse_frontmatter(text: str) -> dict[str, Any]:
    """Parse ``SKILL.md`` YAML frontmatter verbatim.

    Supports a strict YAML subset: plain and quoted scalars, ``|``/``>`` block
    scalars, block and flow lists of scalars, and nested mappings. Raises
    ``FrontmatterError`` for anything else rather than guessing.
    """
    lines = text.splitlines()
    if not lines or lines[0].rstrip() != "---":
        raise FrontmatterError("SKILL.md must begin with '---' frontmatter")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].rstrip() == "---")
    except StopIteration:
        raise FrontmatterError("unterminated frontmatter") from None
    body = lines[1:end]
    meta, used = _mapping(body, 0)
    if any(line.strip() and not line.lstrip().startswith("#") for line in body[used:]):
        raise FrontmatterError(f"unsupported YAML line: {body[used]!r}")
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


def _walk(top: Path) -> list[tuple[Path, list[str], list[str]]]:
    """``os.walk`` without symlinked or ignored directories, sorted for stable output."""
    out: list[tuple[Path, list[str], list[str]]] = []
    for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = [
            d for d in sorted(dirnames) if d not in _IGNORED_PARTS and not (cur / d).is_symlink()
        ]
        out.append((cur, dirnames, sorted(f for f in filenames if f not in _IGNORED_PARTS)))
    return out


@dataclass
class _Skill:
    """An admitted skill: its wire entry plus the files and directories it serves."""

    entry: SkillEntry
    files: dict[str, Path]
    dirs: dict[str, Path]


# A skill's cache key: (uri, mtime_ns, size) of every file, in walk order.
_Signature = tuple[tuple[str, int, int], ...]


class SkillCatalog:
    """Read-only catalog of Agent Skills discovered under project skill directories.

    Each skill is admitted whole or omitted: one over ``MAX_SKILL_FILES`` or
    ``MAX_SKILL_BYTES``, with an unreadable file, or with frontmatter outside the
    supported YAML subset is logged and not served. Entries are cached until a
    file's path, mtime, or size changes.
    """

    def __init__(self, cwd: Path, roots: list[Path] | None = None) -> None:
        self.cwd = cwd.resolve()
        self._explicit_roots = roots is not None
        self.roots = (
            [r.resolve() for r in roots]
            if roots is not None
            else [self.cwd / ".agents" / "skills", self.cwd / ".claude" / "skills"]
        )
        self._cache: dict[str, tuple[_Signature, _Skill | None]] = {}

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

    def _scan(self, uri: str, rel_dir: str, skill_dir: Path) -> tuple[_Signature, _Skill | None]:
        """Stat a skill's files; reuse the cached entry when nothing changed."""
        files: dict[str, Path] = {}
        dirs: dict[str, Path] = {f"skill://{rel_dir}": skill_dir}
        sig: list[tuple[str, int, int]] = []
        total = 0
        problem = ""
        for cur, dirnames, filenames in _walk(skill_dir):
            for d in dirnames:
                sub = cur / d
                if _is_within(sub, skill_dir):
                    dirs[f"skill://{rel_dir}/{sub.relative_to(skill_dir).as_posix()}"] = sub
            for fname in filenames:
                item = cur / fname
                if problem or not _is_within(item, skill_dir) or not item.is_file():
                    continue
                item_uri = f"skill://{rel_dir}/{item.relative_to(skill_dir).as_posix()}"
                try:
                    st = item.stat()
                except OSError as exc:
                    problem = f"cannot stat {item_uri}: {exc}"
                    continue
                files[item_uri] = item
                sig.append((item_uri, st.st_mtime_ns, st.st_size))
                total += st.st_size
                if len(files) > MAX_SKILL_FILES:
                    problem = f"more than {MAX_SKILL_FILES} files"
                elif total > MAX_SKILL_BYTES:
                    problem = f"larger than {MAX_SKILL_BYTES} bytes"
        key = tuple(sig)
        cached = self._cache.get(uri)
        if cached is not None and cached[0] == key:
            return cached
        if problem:
            log.warning("skill %s omitted: %s", uri, problem)
            return key, None
        return key, self._build(uri, files, dirs)

    def _build(self, uri: str, files: dict[str, Path], dirs: dict[str, Path]) -> _Skill | None:
        manifest: list[SkillResource] = []
        frontmatter: dict[str, Any] = {}
        total = 0
        for item_uri, path in files.items():
            try:
                data = path.read_bytes()
            except OSError as exc:
                log.warning("skill %s omitted: cannot read %s: %s", uri, item_uri, exc)
                return None
            total += len(data)
            if total > MAX_SKILL_BYTES:
                log.warning("skill %s omitted: larger than %d bytes", uri, MAX_SKILL_BYTES)
                return None
            manifest.append(SkillResource(uri=item_uri, digest=sha256_digest(data), size=len(data)))
            if item_uri == uri:
                try:
                    frontmatter = parse_frontmatter(data.decode("utf-8"))
                except (UnicodeDecodeError, FrontmatterError) as exc:
                    log.warning("skill %s omitted: invalid frontmatter: %s", uri, exc)
                    return None
        missing = [k for k in ("name", "description") if not isinstance(frontmatter.get(k), str)]
        if missing:
            log.warning("skill %s omitted: frontmatter lacks %s", uri, ", ".join(missing))
            return None
        entry = SkillEntry(uri=uri, frontmatter=frontmatter, resources=manifest)
        return _Skill(entry=entry, files=files, dirs=dirs)

    def _index(self) -> dict[str, _Skill]:
        """Return admitted skills by ``SKILL.md`` URI."""
        cache: dict[str, tuple[_Signature, _Skill | None]] = {}
        for root in self._safe_roots():
            for cur, _, filenames in _walk(root):
                if "SKILL.md" not in filenames or cur == root:
                    continue
                if not _is_within(cur / "SKILL.md", root):
                    continue
                rel_dir = cur.relative_to(root).as_posix()
                uri = f"skill://{rel_dir}/SKILL.md"
                if uri not in cache:
                    cache[uri] = self._scan(uri, rel_dir, cur)
        self._cache = cache
        return {uri: skill for uri, (_, skill) in cache.items() if skill is not None}

    def list_skills(self, cursor: str | None = None, page_size: int = 50) -> dict[str, Any]:
        skills = self._index()
        ordered = [skills[uri].entry.to_wire() for uri in sorted(skills)]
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
        skill = self._index().get(uri)
        if skill is None:
            return None
        return {
            "resultType": "complete",
            "skill": skill.entry.to_wire(),
            "ttlMs": DEFAULT_TTL_MS,
            "cacheScope": CACHE_SCOPE,
        }

    def list_resources(self) -> list[dict[str, Any]]:
        skills = self._index()
        files = {uri: path for skill in skills.values() for uri, path in skill.files.items()}
        resources: list[dict[str, Any]] = []
        for uri in sorted(files):
            path = files[uri]
            item: dict[str, Any] = {"uri": uri, "name": path.name, "mimeType": _mime_type(path)}
            if uri in skills:
                fm = skills[uri].entry.frontmatter
                item["name"] = fm["name"]
                if fm["description"]:
                    item["description"] = fm["description"]
            resources.append(item)
        return resources

    def read_resource(self, uri: str) -> dict[str, Any] | None:
        path = next((s.files[uri] for s in self._index().values() if uri in s.files), None)
        if path is None or path.is_symlink() or not path.is_file():
            return None
        try:
            data = path.read_bytes()
        except OSError:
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
        normalized = uri.rstrip("/")
        directory = next(
            (s.dirs[normalized] for s in self._index().values() if normalized in s.dirs), None
        )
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
