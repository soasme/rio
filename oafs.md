# Open Agent File System (OAFS v1)

OAFS gives a code-running agent everything beyond its workspace as files, the way Plan 9 does. The agent needs one primitive, `open()`, and no rules beyond what Plan 9 and Inferno already define. Each directory below follows a published manual page, so a model that knows Plan 9 already knows OAFS.

The rules:

1. Everything is a file. `open()` reaches the workspace, a per-call `/tmp`, and the tree below.
2. Reading a directory lists it: one name per line, `/` after subdirectories.
3. A write is one message. Reading the same open file returns the reply.

## Tree

```text
/
├── dev/      cons(3): null pid random sysname time user
├── env/      env(3): one file per variable
├── cmd/      Inferno cmd(3): host commands
├── net/      ip(3) and ndb(8): cs dns tcp/ udp/
├── mnt/      mcp/ skills/ inbox, plus ext/ and extension mounts
└── tmp/      per-call scratch directory
```

Workspace paths are plain files and directories; reading a workspace directory lists it.

## `/dev` (`cons(3)`)

| File | Read |
| --- | --- |
| `null` | `""`; writes are discarded |
| `time` | `seconds nanoseconds ticks hz` |
| `random` | 64 hex digits |
| `pid` | the server's process id |
| `user` | the user name |
| `sysname` | the host name |

## `/env` (`env(3)`)

One read-only file per environment variable. Secrets are filtered out (see [Settings](settings.md)).

## `/cmd` (Inferno `cmd(3)`)

| File | Read | Write |
| --- | --- | --- |
| `/cmd/` | `clone` and one `n/` per command | |
| `/cmd/clone` | reserves `/cmd/n/` and returns `n` | a `ctl` message for a new `n`; the reply is `n` |
| `/cmd/n/ctl` | `n` | `dir <path>` (inside the workspace), `exec <command>`, `kill`, `notify` |
| `/cmd/n/data` | stdout, once the command exits | |
| `/cmd/n/stderr` | stderr, once the command exits | |
| `/cmd/n/wait` | blocks until exit: `pid user sys real 'status'` (`''` is success) | |
| `/cmd/n/status` | `cmd/n opens state wdir arg0` (`Open`, `Execute`, `Done`) | |

```python
f = open("/cmd/clone", "r+")
f.write("exec pytest -q")
n = f.read().strip()
print(open(f"/cmd/{n}/wait").read(), open(f"/cmd/{n}/data").read())
```

Commands run with `bash -c` in their own process group with filtered environment variables, and are killed when the session ends.

`notify` (Rio's addition to `cmd(3)`, before or after `exec`) streams a command into the run's inbox. New output lines arrive about once a second as `system/notify` events from `cmd/n` (data `{"cmd": n, "stream": "stdout"|"stderr"}`, at most 50 lines and 4,000 characters each; the rest stays in `data`). One last event with data `{"cmd": n, "end": true, "status": ..., "returncode": ...}` marks the exit. Events ride on the next `python` result, or block on `/mnt/inbox`, so the model can do other work while tests run:

```python
f = open("/cmd/clone", "r+")
f.write("notify\nexec pytest -q")
n = f.read().strip()
# ...other work; later results end with "[rio inbox KEY: ...] ... from cmd/0]: exit 0 after 41.2s: pytest -q"
```

## `/net` (`ip(3)`, `ndb(8)`)

| File | Behavior |
| --- | --- |
| `cs` | write `[proto!]host!port`, read `/net/<proto>/clone ip!port` |
| `dns` | write `host [ip\|a\|aaaa]`, read `host ip addr` lines |
| `<proto>/clone` | read to allocate connection `n` (`tcp`, `udp`) |
| `<proto>/n/ctl` | `connect host!port`, `announce addr!port`, `hangup` |
| `<proto>/n/data` | read and write the connection |
| `tcp/n/listen` | blocks until a call arrives, returns the new connection `n` |
| `<proto>/n/{local,remote,status}` | endpoints and state |

Policy: cloud metadata and link-local addresses are blocked, `announce` binds to loopback, and host allow/deny lists apply (see [Settings](settings.md)). There is no TLS device; use `curl` through `/cmd`.

## `/mnt`

| Path | Behavior |
| --- | --- |
| `mcp/<server>/` | lists the server's tools |
| `mcp/<server>/<tool>` | read: description and input schema; write `repr(args)`, read `repr(result)` |
| `skills/` | Agent Skills as `<source>/<name>` with descriptions; files below are read-only, remote reads are SHA-256 verified |
| `inbox` | like a plumber port: a read returns new messages (`[sender] body`), blocking until one arrives |
| `scratch/` | bounded per-run scratch store (`<run_dir>/scratch/`, 256 KiB/file, 1 MiB total) that persists across `python` calls without modifying `cwd`; exposed to `/cmd` jobs as `$RIO_SCRATCH` so scripts written to `/mnt/scratch/<name>.py` can be run with `python3 "$RIO_SCRATCH/<name>.py"` |
| `ext/<tool>` | extension tools, called like MCP tools |
| `<ns>/` | extension mounts |

## Errors

| Condition | Exception |
| --- | --- |
| Unknown path | `FileNotFoundError` |
| Write to a read-only file, path outside the workspace, policy block | `PermissionError` |
| Malformed message | `ValueError` |
| Transport or tool failure | `OSError` |
| Blocking read passed the call's deadline | `TimeoutError` |

Blocking reads (`wait`, `data`, `listen`, `inbox`) end at the `python` call's `timeout_s` or cancellation; the command or connection keeps running.

## Security

- The sandbox has no standard library, so every effect goes through `open()`, where policy runs: `pre_cmd` hooks and extension guards before a command starts, `pre_mcp` before a tool call, `net_policy` on `/net`.
- OAFS is location-transparent: an extension can register an `ExecutionBackend` (`rio.register_backend()`) to route workspace files, `/cmd/`, `/net/`, and `/env/` into a container, micro-VM, or remote host. When a `WorkspaceBackend` is registered, Small Python does not mount the host `cwd`.
- `/env` and `/cmd` share one secret filter.
- Repository files never configure MCP servers, hooks, or extensions.
- Commands and connections belong to the session and end with it.
