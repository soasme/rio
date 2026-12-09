"""Documentation pages of the Rio site.

The Get Started landing and motivation pages are defined here; all manual,
protocol, verification, and changelog pages are read directly from Markdown
files so GitHub and the published site never drift apart.
"""

from __future__ import annotations

import html
import posixpath
import re
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
REPO = "https://github.com/soasme/rio"
SMALL_PYTHON = "https://github.com/soasme/small-python"
TT = "https://temporal-typing.julin.ai"
TANNY = "https://tanny.julin.ai"


def _code(lang: str, source: str, *, title: str = "") -> str:
    """Emit a fenced code placeholder rendered with syntax highlighting and Copy button."""
    attrs = f' data-lang="{html.escape(lang)}"'
    if title:
        attrs += f' data-title="{html.escape(title)}"'
    return f'<pre class="code-block"{attrs}><code>{html.escape(source.strip())}</code></pre>'


def _admonition(kind: str, title: str, body_html: str) -> str:
    return (
        f'<div class="admonition {kind}">'
        f'<div class="admonition-title">{html.escape(title)}</div>'
        f'<div class="admonition-body">{body_html}</div>'
        "</div>"
    )


# Pages read from docs/ (or repo-relative paths):
# (slug, title, section, tab, description, path_relative_to_docs, heading_or_None)
MD_PAGES: list[tuple[str, str, str, str, str, str, str | None]] = [
    (
        "get-started/quickstart",
        "Quick Start",
        "Get Started",
        "get-started",
        "Install Rio, run your first Small Python codemode task, add MCP servers, and wire ACP.",
        "quickstart.md",
        None,
    ),
    (
        "manual/cli",
        "CLI Reference",
        "Guides",
        "manual",
        "rio run, rio mcp, rio acp, rio ext, rio snapshot, rio steer, rio version.",
        "cli.md",
        None,
    ),
    (
        "manual/settings",
        "Settings",
        "Guides",
        "manual",
        "User-owned ~/.rio/config.json, ~/.rio/mcp.json, env_policy, net_policy, hooks, snapshots, and OAuth.",
        "settings.md",
        None,
    ),
    (
        "manual/agents",
        "Agent CLIs",
        "Guides",
        "manual",
        "How Rio drives Claude Code, Codex, Gemini CLI, and Antigravity headless over MCP.",
        "agents.md",
        None,
    ),
    (
        "manual/skills",
        "Skills",
        "Guides",
        "manual",
        "Agent Skills (SKILL.md), local discovery, remote ext-skills SHA-256 verification, and /mnt/skills/.",
        "skills.md",
        None,
    ),
    (
        "manual/steering",
        "Steering & Event Inbox",
        "Guides",
        "manual",
        "Human steering (rio steer), peer-agent coordination, live MCP notifications, and /mnt/inbox/.",
        "steering.md",
        None,
    ),
    (
        "manual/sdk",
        "Python SDK",
        "Guides",
        "manual",
        "Embed Small Python codemode, OAFS v1, extensions, and MCP/ACP servers directly in Python.",
        "sdk.md",
        None,
    ),
    (
        "protocols/oafs",
        "Open Agent File System (OAFS v1)",
        "Protocols",
        "protocols",
        "Plan 9-style Open Agent File System v1 specification at /: /dev, /env, /cmd, /proc, /net, /srv, /mnt, /doc.",
        "oafs.md",
        None,
    ),
    (
        "protocols/codemode",
        "Small Python Codemode",
        "Protocols",
        "protocols",
        "The python MCP tool: Small Python std=False runtime, mounts, OAFS progressive disclosure, and limits.",
        "codemode.md",
        None,
    ),
    (
        "protocols/extensions",
        "Extensions API (v1)",
        "Protocols",
        "protocols",
        "Build custom workflows, tools, /mnt/<ns>/ VFS mounts, and hooks around Rio's bare ADE loop.",
        "extensions.md",
        None,
    ),
    (
        "protocols/mcp",
        "MCP & Extensions",
        "Protocols",
        "protocols",
        "OAuth Client Credentials (ext-auth), async Tasks (ext-tasks), Skills (ext-skills), and live notifications.",
        "mcp.md",
        None,
    ),
    (
        "protocols/acp",
        "ACP v1 (Editors)",
        "Protocols",
        "protocols",
        "Run Rio from Zed, JetBrains, or any ACP v1 client over stdio JSON-RPC 2.0.",
        "acp.md",
        None,
    ),
    (
        "verification/architecture",
        "Architecture",
        "Verification",
        "verification",
        "Module boundaries, data flow, run directories, and Rio's safety model.",
        "architecture.md",
        None,
    ),
    (
        "verification/formal",
        "Formal Verification",
        "Verification",
        "verification",
        "21 Temporal Typing models checked by Tanny and 3 Lean 4 behavior models.",
        "verification.md",
        None,
    ),
    (
        "verification/evals",
        "Evaluations",
        "Verification",
        "verification",
        "Isolated Docker coding evaluations, grader calibration, and regression gating.",
        "../evals/README.md",
        None,
    ),
    (
        "changelog",
        "Changelog",
        "Reference",
        "get-started",
        "Release history for Rio.",
        "../CHANGELOG.md",
        None,
    ),
]

FENCE_RE = re.compile(r"^(```|~~~)")
HEAD_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
LANGS = {
    "sh": "bash",
    "shell": "bash",
    "console": "bash",
    "bash": "bash",
    "python": "python",
    "py": "python",
    "json": "json",
    "jsonc": "json",
    "markdown": "text",
    "mermaid": "text",
    "text": "text",
}


def _anchor(text: str, seen: dict[str, int]) -> str:
    """GitHub's anchor of a heading: lowercase, punctuation dropped, spaces to dashes."""
    plain = re.sub(r"[`*_]|\[([^\]]*)\]\([^)]*\)", r"\1", text)
    slug = re.sub(r"[^\w\- ]", "", plain.lower()).replace(" ", "-")
    count = seen.get(slug, 0)
    seen[slug] = count + 1
    return f"{slug}-{count}" if count else slug


def _sections(name: str) -> list[tuple[str, str, list[str]]]:
    """Read docs/<name> into (heading, anchor, lines) per ## section."""
    seen: dict[str, int] = {}
    sections: list[tuple[str, str, list[str]]] = [("", "", [])]
    fenced = False
    for line in (DOCS / name).read_text(encoding="utf-8").splitlines():
        if FENCE_RE.match(line):
            fenced = not fenced
        match = None if fenced else HEAD_RE.match(line)
        if not match:
            sections[-1][2].append(line)
            continue
        level, text = len(match.group(1)), match.group(2)
        if level == 1:
            continue
        anchor = _anchor(text, seen)
        if level == 2:
            sections.append((text, anchor, []))
        else:
            sections[-1][2].append(f"{match.group(1)} {text} {{#{anchor}}}")
    return sections


def _link_map() -> dict[tuple[str, str], tuple[str, str]]:
    """Map (file, anchor) to (slug, anchor) across all Markdown pages."""
    links: dict[tuple[str, str], tuple[str, str]] = {}
    for slug, _title, _sec, _tab, _desc, name, heading in MD_PAGES:
        norm = posixpath.normpath(name)
        links.setdefault((norm, ""), (slug, ""))
        for text, anchor, lines in _sections(name):
            if heading is not None and text != heading:
                continue
            if anchor:
                links[(norm, anchor)] = (slug, "" if heading else anchor)
            for line in lines:
                match = re.search(r"\{#([^}]+)\}$", line)
                if match and not FENCE_RE.match(line):
                    links[(norm, match.group(1))] = (slug, match.group(1))
    return links


def _href(href: str, name: str, slug: str, links: dict[tuple[str, str], tuple[str, str]]) -> str:
    """Resolve a Markdown link inside docs/<name> to a site-relative or GitHub URL."""
    if re.match(r"[a-z]+:", href):
        return href
    path, _, frag = href.partition("#")
    target = (
        posixpath.normpath(posixpath.join(posixpath.dirname(name), path))
        if path
        else posixpath.normpath(name)
    )
    if (target, frag) in links:
        to_slug, anchor = links[(target, frag)]
        if to_slug == slug and anchor:
            return f"#{anchor}"
        return f"{{ROOT}}{to_slug}/" + (f"#{anchor}" if anchor else "")
    if not target.startswith("../") and (DOCS / target).is_file():
        return "{ROOT}" + target + (f"#{frag}" if frag else "")
    repo_path = posixpath.normpath(posixpath.join("docs", target))
    return f"{REPO}/blob/main/{repo_path}" + (f"#{frag}" if frag else "")


def _md_body(
    slug: str, name: str, heading: str | None, links: dict[tuple[str, str], tuple[str, str]]
) -> str:
    parts: list[str] = []
    for text, anchor, lines in _sections(name):
        if heading is None:
            if anchor:
                parts.append(f"## {text} {{#{anchor}}}")
            parts.extend(lines)
        elif text == heading:
            parts.extend(
                line[1:] if line.startswith("###") and "{#" in line else line for line in lines
            )
    body = markdown.markdown("\n".join(parts), extensions=["tables", "fenced_code", "attr_list"])

    def _code_open(match: re.Match[str]) -> str:
        lang = LANGS.get(match.group(1) or "", "text")
        return f'<pre class="code-block" data-lang="{lang}"><code>'

    body = re.sub(r'<pre><code(?: class="language-([\w+-]+)")?>', _code_open, body)
    return re.sub(
        r'href="([^"]+)"',
        lambda m: f'href="{html.escape(_href(html.unescape(m.group(1)), name, slug, links))}"',
        body,
    )


def _md_pages() -> dict[str, dict[str, str]]:
    links = _link_map()
    return {
        slug: {
            "section": section,
            "tab": tab,
            "slug": slug,
            "title": title,
            "description": desc,
            "keywords": f"{title} {name}",
            "body": _md_body(slug, name, heading, links),
        }
        for slug, title, section, tab, desc, name, heading in MD_PAGES
    }


def build_pages(version: str) -> list[dict[str, str]]:
    """Return all documentation pages in sidebar order."""
    md = _md_pages()
    return [
        # =====================================================================
        # SECTION 1: GET STARTED
        # =====================================================================
        {
            "section": "Get Started",
            "tab": "get-started",
            "slug": "",
            "title": "Rio",
            "description": (
                "Run coding agent CLIs headless with Small Python codemode over MCP, "
                "official MCP extensions, and ACP v1 for editors."
            ),
            "keywords": (
                "rio small-python codemode mcp acp claude codex gemini agy temporal-typing"
            ),
            "body": f"""
<p class="lead"><strong>Minimal codemode for frontier coding agents.</strong>
Rio pairs <a href="{SMALL_PYTHON}" target="_blank" rel="noopener">Small Python</a> with
agent CLIs you are already logged in to (Claude Code, Codex, Gemini CLI, or
Antigravity) and gives the model one tool over MCP — <code>python</code>, running core Python 3
language features and builtins only.</p>

<ul class="plain-points">
  <li><strong>No model client, no bash tool.</strong> Each agent CLI keeps its own login and
  harness; Rio exposes one isolated Small Python runtime with mounted <code>cwd</code> and
  ephemeral <code>/tmp</code>.</li>
  <li><strong>MCP extensions &amp; ACP v1.</strong> Supports OAuth Client Credentials
  (<code>ext-auth</code>), async Tasks (<code>ext-tasks</code>), Agent Skills
  (<code>ext-skills</code>), and editor integration via <code>rio acp</code>.</li>
  <li><strong>Formally checked behavior.</strong> 20 <a href="{
                TT
            }/" target="_blank" rel="noopener">Temporal Typing</a>
  models verified by <a href="{TANNY}/" target="_blank" rel="noopener">Tanny</a> plus Lean 4
  behavior models.</li>
</ul>

<p class="quick-links">
  <a href="{{ROOT}}get-started/quickstart/">Quick Start &rarr;</a> &middot;
  <a href="{{ROOT}}protocols/oafs/">OAFS v1 Spec</a> &middot;
  <a href="{{ROOT}}protocols/codemode/">Small Python Codemode</a> &middot;
  <a href="{{ROOT}}protocols/extensions/">Extensions API</a> &middot;
  <a href="{{ROOT}}manual/skills/">Skills</a> &middot;
  <a href="{{ROOT}}manual/sdk/">Python SDK</a> &middot;
  <a href="{{ROOT}}protocols/mcp/">MCP</a> &middot;
  <a href="{{ROOT}}protocols/acp/">ACP v1</a> &middot;
  <a href="{{ROOT}}verification/formal/">Formal Verification</a>
</p>

<h2 id="install">Installation</h2>
{_code("bash", "uv tool install rio")}

<h2 id="at-a-glance">At a Glance</h2>
<p>Run a coding task headless with any supported agent CLI:</p>
{
                _code(
                    "bash",
                    '''$ rio run "Fix gh issue 123."                      # Claude Code (default)
$ rio run --agent codex "Fix gh issue 123."
$ rio run --agent gemini -m gemini-2.5-pro task.md
$ rio run --agent agy "Add tests for the parser."''',
                )
            }
<p>Every tool call executes inside a fresh Small Python worker (<code>std=False</code>) with only
Python 3 builtins (zero custom globals): <code>open()</code> reaches <code>cwd</code>, per-call
<code>/tmp</code>, and <code>/</code> for progressive disclosure and MCP RPC:</p>
{
                _code(
                    "python",
                    '''# Executed by the model via rio's single MCP tool: python
print(open("/fs/").read())  # list cwd without os.listdir
src = open("calculator.py").read()
open("calculator.py", "w").write(src.replace("a // b", "a / b"))

# Submit an async command request to /cmd and await its output
with open("/cmd", "r+") as f:
    f.write("pytest -q")
    job = f.read().strip()
print(open(job + "/wait").read())

# Progressive disclosure & RPC for external MCP servers via open()
print(open("/mnt/mcp/docs/").read())
with open("/mnt/mcp/docs/search", "r+") as f:
    f.write(repr({"query": "tasks"}))
    result = eval(f.read())''',
                    title="codemode call",
                )
            }
<p>Connect Rio directly to Zed or JetBrains over ACP v1:</p>
{
                _code(
                    "json",
                    '''{
  "agent_servers": {
    "Rio": {
      "command": "/absolute/path/to/rio",
      "args": ["acp", "--agent", "claude"]
    }
  }
}''',
                    title="acp.json",
                )
            }

<h2 id="capabilities">What Rio Provides</h2>
<table>
  <thead><tr><th>Surface</th><th>Command</th><th>What it does</th></tr></thead>
  <tbody>
    <tr><td><strong>Headless runner</strong></td><td><code>rio run</code></td><td>Launches Claude, Codex, Gemini, or Antigravity with a lean prompt and <code>rio mcp</code>, restores launch files, reports OSC 7501 status</td></tr>
    <tr><td><strong>Codemode MCP server</strong></td><td><code>rio mcp</code></td><td>Serves <code>python</code> (Small Python), <code>io.modelcontextprotocol/tasks</code>, and <code>io.modelcontextprotocol/skills</code> over stdio JSON-RPC</td></tr>
    <tr><td><strong>OAFS v1 VFS</strong></td><td><code>open("/...")</code></td><td>Plan 9-style <a href="{{ROOT}}protocols/oafs/">Open Agent File System v1</a>: <code>/fs/</code>, <code>/dev/</code>, <code>/env/</code>, <code>/cmd/</code>, <code>/proc/</code>, <code>/net/</code>, <code>/srv/</code>, <code>/mnt/mcp/</code>, <code>/mnt/skills/</code>, <code>/mnt/inbox/</code>, and <code>/doc/</code></td></tr>
    <tr><td><strong>ACP v1 server</strong></td><td><code>rio acp</code></td><td>Exposes Rio to Zed, JetBrains, and other ACP clients with streaming updates, cancellation, and isolated per-session <code>mcpServers</code></td></tr>
    <tr><td><strong>Extension API (v1)</strong></td><td><code>rio ext</code></td><td>Stable typed Python API for lifecycle hooks, custom <code>/mnt/&lt;ns&gt;/</code> VFS mounts, tools, dynamic MCP servers, flags, and workflow loops across all CLIs</td></tr>
  </tbody>
</table>

<h2 id="next-steps">Where to Start</h2>
<ul>
  <li><strong>First time using Rio?</strong> Follow the <a href="{{ROOT}}get-started/quickstart/">Quick Start</a>.</li>
  <li><strong>Wiring an editor?</strong> Read <a href="{{ROOT}}protocols/acp/">ACP v1 (Editors)</a> and <a href="{{ROOT}}manual/settings/">Settings</a>.</li>
  <li><strong>Inspecting guarantees?</strong> Read <a href="{{ROOT}}verification/formal/">Formal Verification</a> and <a href="{{ROOT}}verification/evals/">Evaluations</a>.</li>
</ul>
""",
        },
        {
            "section": "Get Started",
            "tab": "get-started",
            "slug": "get-started/why",
            "title": "Why Rio?",
            "description": (
                "Why Small Python codemode over raw bash, why drive existing CLIs, "
                "and why model-check the agent harness."
            ),
            "keywords": "why motivation codemode small-python bash mcp acp",
            "body": f"""
<p>Most coding agent frameworks either lock you into one provider's client or hand the model a
sprawling menu of bespoke file, search, and edit tools. A lean prompt plus one general execution
primitive keeps the harness simple and lets frontier models manage their own workflow.
Rio uses <strong>Small Python codemode instead of bash</strong>.</p>

<h2 id="codemode-not-bash">Codemode Instead of Bash</h2>
<p>Instead of spawning arbitrary shell pipelines, Rio gives the model one <code>python</code> tool
running in <a href="{SMALL_PYTHON}" target="_blank" rel="noopener">Small Python</a> with
<code>std=False</code>:</p>
<ul>
  <li><strong>Builtins only.</strong> No standard library imports (<code>os</code>,
  <code>subprocess</code>, <code>socket</code>) — just core Python 3 language features and
  builtins.</li>
  <li><strong>Explicit filesystem boundary.</strong> Only <code>cwd</code> and a fresh per-call
  <code>/tmp</code> are mounted for <code>open()</code>; <code>/tmp</code> disappears when the
  call ends.</li>
  <li><strong>Progressive disclosure via <code>open("/...")</code>.</strong> External MCP
  servers, tool schemas, directory listings, and Agent Skills are read on demand through Python's
  builtin <code>open()</code>, with zero custom globals and zero schema bloat in the prompt.</li>
</ul>

<h2 id="comparison">How It Compares</h2>
<table>
  <thead><tr><th>Approach</th><th>Execution tool</th><th>External MCP</th><th>Verification</th></tr></thead>
  <tbody>
    <tr><td>First-party CLIs</td><td>Many built-in tools + shell</td><td>Injected into prompt schemas</td><td>Unit tests</td></tr>
    <tr><td>Shell-only harnesses</td><td>Raw <code>bash</code></td><td>CLI wrapper via bash</td><td>Benchmarks &amp; tests</td></tr>
    <tr><td><strong>Rio</strong></td><td>One Small Python <code>python</code> tool (builtins only)</td><td>Virtual <code>open("/...")</code> (async <code>/cmd/</code> + MCP + skills + <code>/mnt/inbox/</code> + extensions)</td><td>20 Temporal Typing models + Lean 4 + Docker evals</td></tr>
  </tbody>
</table>

<h2 id="design-rules">Rules Rio Keeps</h2>
{_admonition("important", "No hidden state in the harness", "<p>Rio holds no model API keys and no conversation database. Agent CLIs own credentials and history; Rio owns only the lean prompt, the Small Python codemode boundary, and protocol hygiene.</p>")}
<ul>
  <li><strong>Capability-gated protocols.</strong> Rio never returns a task handle unless the
  caller declared <code>io.modelcontextprotocol/tasks</code>, and never calls
  <code>resources/directory/read</code> unless the server declared
  <code>directoryRead: true</code>.</li>
  <li><strong>Verified on every change.</strong> <code>ruff</code>, <code>mypy</code>,
  <code>pytest</code>, <code>tanny check</code>, and <code>lake build</code> run together on every
  commit. See <a href="{{ROOT}}verification/formal/">Formal Verification</a>.</li>
</ul>
""",
        },
        md["get-started/quickstart"],
        # =====================================================================
        # SECTION 2: GUIDES
        # =====================================================================
        md["manual/cli"],
        md["manual/settings"],
        md["manual/agents"],
        md["manual/skills"],
        md["manual/steering"],
        md["manual/sdk"],
        # =====================================================================
        # SECTION 3: PROTOCOLS
        # =====================================================================
        md["protocols/oafs"],
        md["protocols/codemode"],
        md["protocols/extensions"],
        md["protocols/mcp"],
        md["protocols/acp"],
        # =====================================================================
        # SECTION 4: VERIFICATION
        # =====================================================================
        md["verification/architecture"],
        md["verification/formal"],
        md["verification/evals"],
        # =====================================================================
        # SECTION 5: REFERENCE
        # =====================================================================
        md["changelog"],
    ]
