# Skills

Rio supports the [Agent Skills](https://agentskills.io/) specification and the MCP Skills extension (`io.modelcontextprotocol/skills`), surfacing both local project skills and remote MCP skill catalogs through progressive disclosure under `/mnt/skills/`.

No skill contents are injected into the system prompt up front. The agent lists available skills on demand and reads only the files it needs.

## Directory Layout

Place local skills in either `<cwd>/.agents/skills/<name>/` or `<cwd>/.claude/skills/<name>/`:

```text
.agents/skills/
└── release-checks/
    ├── SKILL.md
    ├── checklist.md
    └── scripts/
        └── verify.py
```

Every skill directory contains a `SKILL.md` with YAML frontmatter:

```markdown
---
name: release-checks
description: Run release gates and changelog checks before tagging.
---

# Release Checks

1. Run `make check` via `/cmd`.
2. Verify `CHANGELOG.md` includes the version heading.
```

## Progressive Disclosure via `/mnt/skills/`

Inside Small Python codemode, skills are read through standard `open()`:

```python
# 1. List all local and remote skills with 1-line descriptions
print(open("/mnt/skills/").read())

# 2. Read a local skill's instructions
print(open("/mnt/skills/local/release-checks/SKILL.md").read())

# 3. List supporting files in a skill directory
print(open("/mnt/skills/local/release-checks/").read())

# 4. Read a skill served by an external MCP server
print(open("/mnt/skills/docs-server/api-guide/SKILL.md").read())
```

All `/mnt/skills/` paths are strictly read-only (`PermissionError` on write).

## Security & Integrity

- **Symlink containment**: `SkillCatalog` rejects symlinks that resolve outside the skill root directory.
- **Per-skill limits**: a skill may have at most 512 files and 16 MiB in total. A skill over either limit, with an unreadable file, or without valid frontmatter is omitted entirely and logged; no partial manifest is served.
- **Verbatim frontmatter**: `skills/list` and `skills/get` return frontmatter exactly as written. `name` and `description` are required. The parser accepts a strict YAML subset: plain and quoted scalars, `|`/`>` block scalars, block and flow lists of scalars, and nested mappings. Anything else (anchors, flow mappings, multi-line plain scalars) omits the skill.
- **Caching**: digests are cached per skill and recomputed only when a file's path, mtime, or size changes.
- **SHA-256 verification**: `rio mcp` computes `sha256:<hex>` digests for every resource in `skills/list` and `skills/get`. When reading a remote skill from `/mnt/skills/<server>/<path>`, `McpClient` verifies the returned bytes against the manifest size and digest and raises an error on any mismatch (`specs/mcp_skills.py`).
- **Capability gating**: `McpClient` only calls `skills/list` / `skills/get` when the remote server advertises `io.modelcontextprotocol/skills`, and only calls `resources/directory/read` when `directoryRead: true`.

## Serving Skills over MCP

`rio mcp` automatically publishes local skills over stdio MCP (`skills/list`, `skills/get`, `resources/list`, `resources/read`, and `resources/directory/read`). See [MCP & Extensions](mcp.md) for the wire protocol.
