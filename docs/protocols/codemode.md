# Small Python Codemode

Instead of giving the model a raw shell (`bash`), Rio exposes one MCP tool: **`python`**, backed by [Small Python](https://pypi.org/project/small-python/) (`small-python >= 0.11.0`).

## Why Codemode?

Each `python` call runs in a fresh, isolated Small Python worker process configured with `std=False`:

- **Core Python 3 + builtins only**: no `os`, `sys`, `subprocess`, `socket`, or other standard library imports.
- **Scoped file access**: `open()` can reach only the mounted working directory (`cwd`) and a fresh per-call `/tmp` directory created via `tempfile.TemporaryDirectory`.
- **Ephemeral scratch space**: `/tmp` is automatically removed as soon as the call finishes, fails, or times out.
- **Model-chosen timeout**: every call chooses its own `timeout_s` (`1` to `86400`, default `120`).
- **Explicit external capabilities**: anything outside local file manipulation goes through configured MCP servers via `mcp_tools`, `mcp_call`, `mcp_skills`, and `mcp_read_skill`.

## Tool Schema

`rio mcp` exposes one tool in `tools/list`:

```json
{
  "name": "python",
  "inputSchema": {
    "type": "object",
    "properties": {
      "code": { "type": "string" },
      "timeout_s": { "type": "integer", "description": "seconds before execution is stopped" }
    },
    "required": ["code"],
    "additionalProperties": false
  }
}
```

Any other tool name (including `bash` or `edit`), a non-string `code`, or an out-of-range / boolean `timeout_s` returns an MCP tool error (`isError: true`) without starting a runtime.

## Host Builtins Inside Codemode

Every Small Python runtime mounts `cwd` and `/tmp` before executing code and defines four host functions:

| Function | Signature | Behavior |
| --- | --- | --- |
| `mcp_tools` | `mcp_tools(query: str = "") -> list[dict]` | Lazily lists `server.tool` definitions from configured external MCP servers matching all query words. |
| `mcp_call` | `mcp_call(name: str, args: dict \| None = None) -> Any` | Calls `server.tool`. Automatically polls `io.modelcontextprotocol/tasks` handles when returned. |
| `mcp_skills` | `mcp_skills(query: str = "") -> list[dict]` | Lists skills from external MCP servers declaring `io.modelcontextprotocol/skills` and records SHA-256 digests. |
| `mcp_read_skill` | `mcp_read_skill(server: str, uri: str) -> str` | Reads a skill file via `resources/read` and verifies its SHA-256 digest against the held manifest. |

## Example

```python
# Read, inspect, and update a file in cwd using only Python 3 builtins
src = open("calculator.py").read()
updated = src.replace("return a // b", "return a / b")
open("calculator.py", "w").write(updated)
print("updated", len(updated), "chars")
```

Attempting a standard library import raises `ModuleNotFoundError` and appends a concise reminder:

```text
File "<codemode>", line 1
ModuleNotFoundError: No module named 'os'
Small Python provides core Python 3 language features and builtins only (no stdlib imports).
[exit 1, 0.0s]
```

## Output Formatting & Truncation

Every call streams its printed output to `~/.rio/runs/<RUN_ID>/out/NNNN.txt` (numbered `0001.txt`, `0002.txt`, ...).

- Output up to **40,000 bytes** is returned verbatim.
- Output over **40,000 bytes** shows the first 20,000 bytes and last 20,000 bytes separated by `[N bytes omitted; full output: /path/to/0001.txt]`.
- Every call ends with a single status line:
  - `[exit N, Ts]` — normal completion or `SystemExit(N)`
  - `[killed after Ns timeout]` — `small_python.Timeout`
  - `[worker error, Ts]` — unexpected worker termination

The bounds of `timeout_ok` and `window` are checked directly by Tanny (`src/rio/tools.py`), and the mount-before-exec and cleanup lifecycle is checked in `specs/codemode_call.py`.
