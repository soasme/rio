# Small Python Codemode

Instead of giving the model a raw shell (`bash`), Rio exposes one MCP tool: **`python`**, backed by [Small Python](https://pypi.org/project/small-python/) (`small-python >= 0.11.2`).

## Why Codemode with Only Builtins?

Each `python` call runs in a fresh, isolated Small Python worker process configured with `std=False` and **zero custom globals**. Use `python` to orchestrate files, `/cmd` commands, and `/mnt` MCP services:

- **Core Python 3 + builtins + four small modules**: `json` (`dumps`, `loads`, `dump`, `load`, `JSONDecodeError`), `os` (`getcwd`, `listdir`, `walk`, `sep`), `os.path` (`join`, `split`, `dirname`, `basename`, `splitext`, `exists`, `isfile`, `isdir`, `getsize`), and `sys` (`argv`, `exit`, `stdout`, `stderr`). They read files through `open()` and have no process, environment, or network access. Paths outside `cwd` and `/tmp` follow `open()`: `listdir` and `getsize` raise `PermissionError`, and `exists`, `isfile`, `isdir` return `False`. `os.path.islink` is also available, and `walk` skips unreadable directories and does not follow symlinks. Other standard library imports fail, and there are no custom host functions in `globals()`.
- **Stateless across calls**: every `python` call starts a fresh interpreter — variables and functions defined in one call do not exist in the next. Persist data or reusable scripts in `/mnt/scratch/`.
- **Full Python 3 via `/mnt/scratch/` + `/cmd`**: when a task needs other stdlib (`re`, `csv`, `datetime`, etc.) or third-party libraries, write a script to `/mnt/scratch/<name>.py` and run `python3 "$RIO_SCRATCH/<name>.py"` through `/cmd`.
- **One capability boundary (`open()`)**: `open()` accesses files in `cwd`, a fresh per-call `/tmp` scratch directory, and Rio's virtual `/` namespace for progressive disclosure and MCP RPC.
- **Ephemeral scratch space**: `/tmp` is automatically removed when the call finishes, fails, or times out.
- **Model-chosen timeout**: every call chooses its own `timeout_s` (`1` to `86400`, default `120`). The timeout also bounds blocking reads such as `/cmd/n/wait`, `/mnt/inbox`, and `/net` `listen`/`data`: when it runs out they raise `TimeoutError` and the job keeps running, so read it again in a later call. A `/mnt/mcp/<server>/<tool>` call waits for the external server until the timeout, then rio sends it `notifications/cancelled` (or `tasks/cancel` for a task) and raises `OSError`.
- **Cancellation**: MCP `notifications/cancelled` stops a running call (including one blocked in a `/` read); a cancelled `tools/call` gets no response.

## Tool Schema

By default, `rio mcp` exposes one tool in `tools/list` (`python`). Loaded extensions that register tools with `exposure="direct"` append additional entries to `tools/list`.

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

Any unknown tool name (including `bash` or `edit`), a non-string `code`, or an out-of-range / boolean `timeout_s` returns an MCP tool error (`isError: true`) without starting a runtime. `rio mcp` also accepts the `rio/steer` request (returning `{"ok": true, "id": "..."}`) to inject events directly into the server's inbox.

## Files

`open()` reaches the workspace, a per-call `/tmp`, and the [OAFS](oafs.md) tree at `/`. Three rules cover all of it: everything is a file, reading a directory lists it, and a write is one message whose reply is read from the same open file.

New messages from `rio steer`, ACP `_rio/steer`, and external MCP server notifications are appended once to the next `python` result, above the status line (see [Steering](steering.md)).

## Examples

```python
# Explore and edit project files using only Python 3 builtins
print(open(".").read())
src = open("calculator.py").read()
open("calculator.py", "w").write(src.replace("return a // b", "return a / b"))

# Run a command (Inferno cmd(3)) and read its result
f = open("/cmd/clone", "r+")
f.write("exec pytest -q")
n = f.read().strip()
print(open(f"/cmd/{n}/wait").read(), open(f"/cmd/{n}/data").read())
```

```python
# Progressive MCP discovery and call via open()
print(open("/mnt/mcp/").read())  # server names only
print(open("/mnt/mcp/docs/").read())  # tool names
print(open("/mnt/mcp/docs/search").read())  # single tool schema

with open("/mnt/mcp/docs/search", "r+") as f:
    f.write(repr({"query": "tasks"}))
    result = eval(f.read())
print(result)
# When you need stdlib or full Python 3, write a script to /mnt/scratch/ and run python3 via /cmd
open("/mnt/scratch/parse.py", "w").write("import json\nprint(json.dumps({'ok': True}))\n")
f = open("/cmd/clone", "r+")
f.write('exec python3 "$RIO_SCRATCH/parse.py"')
n = f.read().strip()
print(open(f"/cmd/{n}/wait").read(), open(f"/cmd/{n}/data").read())
```

Attempting any other standard library import raises `ModuleNotFoundError` with an actionable hint:

```text
File "<codemode>", line 1
ModuleNotFoundError: No module named 're'
Small Python provides core Python 3 and only small `json`, `os`, `os.path`, and `sys` modules. Use python to orchestrate files, /cmd, and /mnt services; for other stdlib or full Python 3, write a script to /mnt/scratch/<name>.py and run `python3 "$RIO_SCRATCH/<name>.py"` via /cmd.
[exit 1, 0.0s]
```

Referencing a variable or function from an earlier call raises `NameError` with a fresh-interpreter reminder:

```text
File "<codemode>", line 1
NameError: name 'helper' is not defined
Each python call starts a fresh interpreter; variables and functions from earlier calls do not persist. Redefine helpers inline, or store reusable scripts and state in /mnt/scratch/.
[exit 1, 0.0s]
```

## Output Formatting & Truncation

Every call streams its printed output to `~/.local/state/rio/runs/<RUN_ID>/out/NNNN.txt` (`0001.txt`, `0002.txt`, ...).

- Output up to **40,000 bytes** is returned verbatim.
- Output over **40,000 bytes** shows the first 20,000 bytes and last 20,000 bytes separated by `[N bytes omitted; full output: /path/to/0001.txt]`.
- Every call ends with a status line: `[exit N, Ts]`, `[killed after Ns timeout]`, `[cancelled, Ts]`, or `[worker error, Ts]`.
- Inside `rio run` and `rio acp`, live context size, token count, and cost are tracked in `~/.local/state/rio/runs/<RUN_ID>/meter.json` and attached as out-of-band metadata (`tool_call_update.rawOutput.meter` and `rio-web`'s live SSE stream) rather than injected into the model's tool output.

The bounds of `timeout_ok` and `window` are checked by Tanny (`src/rio/tools.py`), the mount-before-exec cleanup, deadline-bounded blocking reads, and cancellation lifecycle in `specs/codemode_call.py`, and `/` VFS write gating and lazy connection in `specs/rio_vfs.py`.

### Differences from CPython

The four modules match CPython for the calls they provide, with these exceptions:

- A path outside `cwd` and `/tmp`, or a symlink that leaves them, is denied instead of read (`exists` returns `False` where CPython returns `True`).
- `/`, `/mnt`, and the other OAFS roots list Rio's virtual tree, not the host.
- `os.listdir` and `os.walk` return names sorted; CPython's order is arbitrary.
- `os.path.getsize` fails on directories, and a dangling symlink counts as existing.
- `sys.stderr` writes to the same output as `sys.stdout`, and `sys.argv` is `['']`.
- `json.dumps` and `json.loads` take only the keywords listed above; others raise `TypeError`.
