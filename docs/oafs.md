# Open Agent File System (OAFS v1)

The **Open Agent File System (OAFS)** is a tool-agnostic, Plan 9-based protocol that exposes every capability a coding agent needs — workspace listings, devices, environment, asynchronous commands, process control, networking, service discovery, mounted tools, skills, live events, and documentation — as a standard Plan 9 virtual filesystem rooted at `/` behind a single primitive: `open(path, mode)`.

OAFS is not tied to any specific agent harness, language runtime, or vendor. Any runtime (Python, JavaScript, Lua, WASM, or a shell-free REPL) can implement OAFS v1 at `/`, and any frontier model can operate inside it with a 4-line system prompt using Plan 9 conventions it already knows.

## Design Principles

1. **Pure Plan 9 root (`/`).** Standard capabilities live at their Plan 9 locations: `/dev/` (`cons(3)`), `/env/` (`env(3)`), `/proc/` (`proc(3)`), `/net/` (`ip(3)`, `ndb(8)`), `/srv/` (`srv(3)`), `/mnt/` (`namespace(4)`), `/tmp/`, plus `/cmd/` (Inferno `cmd(3)`), `/fs/`, and `/doc/`. No harness-specific root prefix.
2. **One capability primitive.** Agents interact with the host solely through `open(path, mode)` (`read`, `write`, `close`). Zero bespoke tool catalogs, zero custom host globals, and no standard library escape hatches (`os`, `subprocess`, `socket`).
3. **Progressive disclosure by construction.** Prompts stay minimal. The agent reads `/` to discover namespaces, `/srv/oafs` for machine-readable capabilities, `/mnt/` for mounted services, and leaf files only on demand.
4. **Harness-agnostic and portable.** Moving an agent between harnesses, models, or editors requires no prompt rewrite as long as the harness serves OAFS v1.
5. **Fail-closed containment.** Read-only paths reject writes, traversal is rejected, secrets are scrubbed before entering `/env/` or `/cmd/`, and `/proc/` and `/net/` are strictly scoped to the session. OAFS policies (such as `/net/` host rules) bind only the paths they guard; a harness that offers `/cmd/` gives commands the host's own authority, so enforced isolation belongs to the OS (container, VM, sandbox).

## Namespace Layout (`/`)

```text
/
├── fs/                 Workspace directory listings inside cwd (read-only)
├── dev/                Plan 9 cons(3) devices: null (rw), time, random, pid, user, sysname, wd, osversion
├── env/                Plan 9 env(3) read-only secret-scrubbed session environment
├── cmd/                Inferno cmd(3) async commands: /cmd (submit) -> /cmd/<id>/{status,output,wait,ctl}
├── proc/               Plan 9 proc(3) session processes: /proc/<pid>/{status,args,cwd,fd,output,wait,ctl,note,notepg}
├── net/                Plan 9 ip(3)/ndb(8) networking: /net/{cs,dns,tcp,udp,tls}
├── srv/                Plan 9 srv(3) location of the /srv/oafs manifest
├── mnt/                Plan 9 mounted external & extension services
│   ├── mcp/            External MCP servers (/mnt/mcp/<server>/<tool>)
│   ├── skills/         Agent Skills (/mnt/skills/<source>/<path>)
│   ├── inbox/          Steering & live event inbox
│   ├── ext/            Extension tools (/mnt/ext/<tool>)
│   └── <custom>/       Custom extension VFS mounts
├── doc/                Read-only bundled documentation (/doc/oafs, ...)
└── tmp/                Per-call ephemeral scratch directory
```

Workspace files inside `cwd` are accessed directly via relative `open("path", mode)` calls. Absolute paths under `cwd` always reach the workspace, even when `cwd` itself sits under an OAFS root (for example WSL's `/mnt/c/...`).

## Path Rules & I/O Semantics

### Path Normalization

- Paths MUST be UTF-8 strings separated by `/`.
- Implementations MUST reject paths containing NUL bytes (`\x00`), empty interior segments (`//`), `.`, or `..` with `PermissionError`.
- Paths escaping the workspace or referencing symlinks outside `cwd` MUST raise `PermissionError`.
- Trailing `/` MAY be used on directory paths; implementations MUST treat `/dev` and `/dev/` identically for reads.
- Blocking reads (`wait`, `listen`, `data`) MUST end by the calling runtime's deadline or cancellation with `TimeoutError`; the underlying job or connection stays open.

### Open Modes

| Mode | Semantics |
| --- | --- |
| `"r"` | Read-only inspection, directory listing, resource allocation (`clone`), or blocking wait (`wait`, `listen`). Calling `write()` raises `PermissionError`. |
| `"w"` | Write-only control or sink (`ctl`, `note`, `notepg`, `data`, `/dev/null`). Writes execute on `close()` (or on `read()` in `"r+"`). |
| `"r+"` | **Write-then-read RPC.** Zero or more `write(str)` calls buffer a request payload; the first `read()` dispatches the request and returns the response stream. Subsequent `write()` calls start a new request. |

### Standard Errors

| Condition | Exception |
| --- | --- |
| Unknown namespace, path, PID, job, connection, or service | `FileNotFoundError` |
| Write to read-only path, read of write-only file (`ctl`, `notepg`), traversal, policy block, or foreign PID | `PermissionError` |
| Malformed command, invalid argument payload, or out-of-range numeric parameter | `ValueError` |
| Transport/external tool failure or resource limit exceeded | `OSError` |
| Blocking network/wait operation exceeded its deadline | `TimeoutError` |

## Capability Discovery

### Root Index (`/`)

Reading `/` returns a concise plain-text index naming OAFS version, `/srv/oafs`, and one line per top-level namespace with a short usage hint.

### Capability Manifest (`/srv/oafs`)

Every OAFS v1 implementation MUST expose a read-only JSON document at `/srv/oafs`:

```json
{
  "protocol": "oafs",
  "version": 1,
  "implementation": {
    "name": "rio",
    "version": "0.13.1"
  },
  "root": "/",
  "profiles": ["core", "net", "mcp", "skills", "inbox", "doc", "extensions"],
  "namespaces": ["fs", "dev", "env", "cmd", "proc", "net", "srv", "mnt", "doc"],
  "mounts": ["mcp", "skills", "inbox"],
  "limits": {
    "max_output_bytes": 40000,
    "max_net_conns": 64,
    "max_net_read_bytes": 1048576,
    "max_net_write_bytes": 1048576
  }
}
```

| Field | Type | Requirement |
| --- | --- | --- |
| `protocol` | `string` | MUST equal `"oafs"`. |
| `version` | `integer` | MUST equal `1` for this specification. Breaking changes increment `version`; additive fields MUST be ignored by consumers. |
| `implementation` | `object` | `{ "name": string, "version": string }`. |
| `root` | `string` | MUST equal `"/"` for standard OAFS v1 mounts. |
| `profiles` | `string[]` | Supported profiles; MUST include `"core"`. |
| `namespaces` | `string[]` | Active top-level namespaces under `/`. |
| `mounts` | `string[]` | Active service mounts under `/mnt/`. |
| `limits` | `object` | Implementation-enforced bounds (bytes, connections, timeouts). |

## Core Profile (`core`)

Every compliant OAFS v1 harness MUST implement the `core` profile: `/fs/`, `/dev/`, `/env/`, `/cmd/`, `/proc/`, and `/srv/`.

### Workspace Listings — `/fs/`

Lists workspace entries relative to the session working directory (`cwd`) without requiring host `os.listdir`.

| Path | Mode | Behavior |
| --- | --- | --- |
| `/fs/` | `"r"` | Sorted entries in `cwd`; subdirectories end with `/`. |
| `/fs/<dir>` | `"r"` | Sorted entries in `<cwd>/<dir>`. Implementations SHOULD skip `.git` and `__pycache__` noise and MUST block symlink escapes outside `cwd`. |

Strictly read-only (`PermissionError` on write). File reads and writes inside `cwd` use normal relative `open("path", mode)` calls.

### Plan 9 Devices — `/dev/` (`cons(3)`)

Provides minimal host primitives when the execution sandbox strips standard libraries.

| Path | Mode | Format / Semantics |
| --- | --- | --- |
| `/dev/` | `"r"` | Newline-separated list of device names. |
| `/dev/null` | `"r"` / `"w"` / `"r+"` | Data sink: reads return `""`; writes are discarded and return `""`. |
| `/dev/time` | `"r"` | `<epoch_sec> <epoch_ms> <epoch_ns> <iso8601_utc>\n`. |
| `/dev/random` | `"r"` | 32 cryptographically secure random bytes encoded as 64 lowercase hex characters + `\n`. |
| `/dev/pid` | `"r"` | Numeric PID of the serving host process + `\n`. |
| `/dev/user` | `"r"` | Current effective username + `\n`. |
| `/dev/sysname` | `"r"` | `<os> <arch>\n` (lowercase, e.g. `darwin arm64`, `linux x86_64`). |
| `/dev/wd` | `"r"` | Resolved absolute working directory path + `\n`. |
| `/dev/osversion` | `"r"` | `OAFS/1 <impl>/<version>\n`. |

Only `/dev/null` is writable; writing any other `/dev/*` path MUST raise `PermissionError`.

### Session Environment — `/env/` (`env(3)`)

Exposes the session's secret-scrubbed environment variables.

| Path | Mode | Behavior |
| --- | --- | --- |
| `/env/` | `"r"` | Sorted newline-separated list of visible variable names. |
| `/env/<NAME>` | `"r"` | Exact string value of `<NAME>` (no appended newline), or `FileNotFoundError` if unset or scrubbed. |

- `/env/` MUST be strictly read-only (`PermissionError` on write) so sandboxed code cannot poison `PATH`, `LD_PRELOAD`, or `BASH_ENV`.
- `/env/` MUST apply the same secret-scrubbing policy used for `/cmd/` subprocesses (dropping `*KEY*`, `*SECRET*`, `*TOKEN*`, and similar credentials by default).

### Asynchronous Commands — `/cmd/` (`cmd(3)`)

Submits shell commands asynchronously in isolated process groups so commands can run across turns and be polled, awaited, or cancelled.

| Path | Mode | Behavior |
| --- | --- | --- |
| `/cmd/` | `"r"` | Usage summary plus submitted jobs (`<id>\t<status>\t<command>`). |
| `/cmd` or `/cmd/new` | `"r+"` / `"w"` | Write a command string or JSON/dict `{"command": "...", "timeout_s": N}`. Returns `/cmd/<id>\n` immediately. |
| `/cmd/<id>` | `"r"` | Metadata summary (`job`, `pid`, `proc`, `status`, `command`, `output_file`, sub-files). |
| `/cmd/<id>/status` | `"r"` | Non-blocking state: `running`, `stopped`, `exited N (Ts)`, `killed (Ns timeout)`, or `cancelled`. |
| `/cmd/<id>/output` | `"r"` | Non-blocking truncated output snapshot plus status footer. |
| `/cmd/<id>/wait` | `"r"` | Blocks until completion and returns final truncated output plus status footer. |
| `/cmd/<id>/ctl` | `"w"` / `"r+"` | Write `"kill"` or `"cancel"` to kill the process group (`SIGKILL`) and mark the job `cancelled`. |

All remaining jobs MUST be terminated cleanly when the OAFS server shuts down.

### Process Control — `/proc/` (`proc(3)`)

Plan 9-compatible inspection and control strictly scoped to processes spawned by the current session. Foreign host PIDs MUST NEVER be listed, inspected, or signalled (`FileNotFoundError`).

| Path | Mode | Format / Semantics |
| --- | --- | --- |
| `/proc/` | `"r"` | Usage summary plus `<pid>\t<state>\t<job_id>\t<command>` rows. |
| `/proc/<pid>/` | `"r"` | Lists `args`, `ctl`, `cwd`, `fd`, `note`, `notepg`, `output`, `status`, `wait`. |
| `/proc/<pid>/status` | `"r"` | `<name> <user> <state> <elapsed_ms> <timeout_ms> <pgid> <job_id>\n` where `<state>` is one of `Running`, `Stopped`, `Exited`, `Killed`, `Cancelled`. |
| `/proc/<pid>/args` | `"r"` | Command line passed to the process. |
| `/proc/<pid>/cwd` | `"r"` | Working directory of the process. |
| `/proc/<pid>/fd` | `"r"` | Open standard descriptors (`0 r /dev/null`, `1 w <out>`, `2 w <out>`). |
| `/proc/<pid>/output` | `"r"` | Non-blocking combined stdout/stderr snapshot. |
| `/proc/<pid>/wait` | `"r"` | Blocks until exit and returns Plan 9 `wait(2)` format: `<pid> <elapsed_ms> '<status>'\n` (`''`, `'exit N'`, `'killed: timeout'`, or `'killed'`). |
| `/proc/<pid>/ctl` | `"w"` / `"r+"` | Control verbs: `stop`, `start`, `waitstop`, `kill`, `killgrp`, `interrupt`, `terminate`, `hangup`. Reading raises `PermissionError`. |
| `/proc/<pid>/note` | `"r"` / `"w"` / `"r+"` | Write a note (`interrupt`, `terminate`, `hangup`, `alarm`, `stop`, `cont`, `kill`, `usr1`, `usr2`) to `<pid>`; read recorded notes posted to `<pid>`. |
| `/proc/<pid>/notepg` | `"w"` / `"r+"` | Deliver a note to the process's entire process group (`pgid`). Reading raises `PermissionError`. |

### Service Registry — `/srv/` (`srv(3)`)

Read-only. Holds the capability manifest; mounted services are listed under `/mnt/` and peers under `/mnt/inbox/peers`.

| Path | Mode | Behavior |
| --- | --- | --- |
| `/srv/` | `"r"` | `oafs`. |
| `/srv/oafs` | `"r"` | JSON capability manifest defined in [Capability Manifest](#capability-manifest-srvoafs). |

Strictly read-only (`PermissionError` on write).

## Networking Profile (`net`)

Optional Plan 9 `ip(3)` and `ndb(8)` networking namespace. When supported, `"net"` appears in `/srv/oafs` `profiles`.

| Path | Mode | Behavior |
| --- | --- | --- |
| `/net/` | `"r"` | Index of `tcp/`, `udp/`, `tls/`, `cs`, `dns`, and active connections. |
| `/net/cs` | `"r+"` | Connection server: write `[proto!]host!port` and read `/net/<proto>/clone <ip>!<port>` lines. |
| `/net/dns` | `"r+"` | DNS lookup: write `<host> [ip\|a\|aaaa]` and read `<host> ip <addr>` lines. |
| `/net/<proto>/` | `"r"` | Lists `clone` and allocated connection ids (`0/`, `1/`, ...) for `tcp`, `udp`, `tls`. |
| `/net/<proto>/clone` | `"r"` / `"r+"` | Read to allocate connection `<id>`; or write an initial `ctl` verb in `"r+"` mode and read `<id>`. |
| `/net/<proto>/<id>/ctl` | `"w"` / `"r+"` | `connect host!port`, `announce addr!port` (`tcp`/`udp`), `timeout <sec>`, `hangup`, `close`. |
| `/net/<proto>/<id>/data` | `"r"` / `"w"` | Stream or datagram I/O (bounded per read/write; `""` on EOF). |
| `/net/tcp/<id>/listen` | `"r"` | Blocks until a peer connects to an announced TCP listener and returns `<accepted_id>`. |
| `/net/<proto>/<id>/{status,local,remote}` | `"r"` | State (`Allocated`, `Announced`, `Established`, `Closed`) and `<ip>!<port>` endpoints. |

**Security defaults**: implementations MUST block cloud metadata/link-local addresses (`169.254.0.0/16`, `fe80::/10`, `metadata.google.internal`) unless explicitly opted in, MUST restrict `announce` to loopback by default, MUST cap open connections, and MUST close all sockets on session shutdown.

## Mounted & Ecosystem Profiles (`/mnt/`, `/doc/`)

External and extension services follow Plan 9 `namespace(4)` and mount under `/mnt/` (keeping `/` small and collision-free). Documentation lives under `/doc/`.

| Profile | Mount | Purpose |
| --- | --- | --- |
| `mcp` | `/mnt/mcp/` | Lazy discovery of external MCP servers (`/mnt/mcp/<server>/`), single-tool schema reads (`/mnt/mcp/<server>/<tool>`), and `"r+"` RPC invocation returning `repr(result)` or JSON. |
| `skills` | `/mnt/skills/` | Local and remote Agent Skills (`/mnt/skills/<source>/<path>`); remote reads MUST verify content digests (SHA-256). |
| `inbox` | `/mnt/inbox/` | Ordered steering and external event inbox (`unread`, `wait`, `peers`, `<id>`, `<id>/ack`, `subscribe`, `unsubscribe`, write to steer peers). |
| `extensions` | `/mnt/ext/` and `/mnt/<ns>/` | User-installed extension tools and custom VFS mounts. Custom mounts MUST NOT override reserved namespaces: `fs`, `dev`, `env`, `cmd`, `proc`, `net`, `srv`, `mnt`, `doc`, `mcp`, `skills`, `inbox`, `ext`. |
| `doc` | `/doc/` | Read-only bundled documentation tree. Implementations SHOULD serve this specification at `/doc/oafs`. |

Reading `/mnt/` lists all active mounts under `/mnt/`.

## Serving OAFS over MCP Resources

Clients that do not run code can read the same tree as standard [MCP resources](https://modelcontextprotocol.io/specification/2025-06-18/server/resources). `rio mcp` lists `oafs:///` in `resources/list`, offers the template `oafs:///{+path}` in `resources/templates/list`, and serves `resources/read` for any `oafs:///<path>` (for example `oafs:///srv/oafs`, `oafs:///cmd/0001/status`, `oafs:///doc/oafs`). Resources are read-only; writes (`/cmd`, `ctl`, RPC) stay behind `open()`. Blocking reads end after 30 seconds. Errors: unknown path `-32002`, invalid or forbidden path `-32602`, other failures `-32603`.

## Serving OAFS over 9P

`rio 9p` serves the same tree over [9P2000](http://9p.io/sys/man/5/INDEX.html) on a
private Unix domain socket (no TCP), so standard 9P clients can mount it:

```sh
rio 9p --socket ~/.rio/9p/rio.sock &
9p -a 'unix!'$HOME/.rio/9p/rio.sock read srv/oafs              # plan9port
sudo mount -t 9p -o trans=unix,version=9p2000 ~/.rio/9p/rio.sock /mnt/rio   # Linux v9fs
```

- **Directories.** A node is a directory if it is `/`, a top-level namespace, or its
  parent's listing names it with a trailing `/`. Listings are the text read at
  `<dir>/`; the first token of each line is a name, and help lines (`word:`), notes
  (`(...)`), and nested keys (`a/b`) are skipped. `/cmd/<id>` and `/proc/<pid>` are
  directories; `/net` lists `cs`, `dns`, `tcp/`, `udp/`, `tls/`; `/cmd` also lists `new`.
- **Files** follow the open modes above. Writes buffer. The first read of a fid opened
  for writing dispatches the write once and returns the response (`"r+"`); a plain read
  reads once. Clunking a fid with unread writes dispatches them (`echo kill > ctl`).
  Later reads slice the cached bytes, so file length is reported as `0`.
- **Walk is lazy.** Any name walks; a missing path fails at read. `.`, `..`, and names
  with `/` are rejected with `permission denied`.
- **Errors.** `FileNotFoundError` is `file does not exist`, `PermissionError` is
  `permission denied`; other errors keep their message. Create and remove are denied;
  wstat is accepted and ignored. Permission bits are advisory: the VFS enforces access.
- **Limits.** `msize` is at most 64 KiB, a fid buffers at most 1 MiB of writes, and each
  read runs with a 60 s deadline. A connection answers one request at a time, so a
  blocking read (`wait`, `listen`) stalls that connection until it ends.

Write a command and read its job in one `ORDWR` fid of `/cmd`, or write to `/cmd/new`
and list `/cmd/` (Linux will not open a directory for writing).

## Minimal System Prompt Specification

Because Plan 9 file conventions are self-describing and already familiar to frontier models, an OAFS v1 harness needs no workflow instructions, no tool parameter catalogs, and no harness-specific rules in the system prompt.

Canonical template (4 lines):

```text
You are a coding agent in a Plan 9-style Open Agent File System (OAFS) environment.
Nothing else is prescribed; manage your approach and context as you see fit.

Tool: python (core Python 3 language features and builtins only; no stdlib imports; model-chosen
timeout_s). Everything is a file via open(): workspace files in {cwd}, ephemeral /tmp, and the
Plan 9 tree at / (read open("/").read() to discover namespaces).

When the task is done, reply without calling a tool: that reply ends the task, so say what was
produced and where.
```

Any non-Python OAFS v1 harness (JavaScript, Lua, WASM, shell-free REPL) substitutes only the runtime sentence.

## Security Model & Containment

1. **No ambient host authority.** Sandbox code has no stdlib (`os`, `subprocess`, `socket`) and zero custom host globals; every effect traverses `/` OAFS virtual files or workspace `open()`.
2. **Untrusted repositories are data, never config.** Harnesses MUST NOT auto-load MCP configs, hooks, or extensions from `<cwd>`.
3. **Secret isolation.** `/env/` and `/cmd/` share the same user-configured secret filter (dropping `*KEY*`, `*SECRET*`, `*TOKEN*` by default).
4. **Session scoping.** `/proc/` exposes only session-spawned PIDs; `/cmd/` and `/net/` reclaim all child process groups and sockets on shutdown.
5. **Fail-closed guards.** Policy violations, malformed paths, and failing pre-execution hooks raise `PermissionError` before side effects occur.

## Conformance Checklist

An implementation is **OAFS v1 Core Conformant** if it satisfies every item below:

- [ ] `open("/").read()` lists mounted namespaces and mentions OAFS v1.
- [ ] `open("/srv/oafs").read()` returns valid JSON with `protocol == "oafs"`, `version == 1`, `root == "/"`, and `"core" in profiles`.
- [ ] Path traversal (`..`, `.`, NUL bytes, symlink escape outside `cwd`) raises `PermissionError` across every namespace.
- [ ] `/fs/` lists `cwd` read-only with `/` on subdirectories.
- [ ] `/dev/` exposes all 8 standard devices; `/dev/null` accepts writes and reads `""`; writing any other `/dev/*` raises `PermissionError`.
- [ ] `/env/` is strictly read-only and hides scrubbed secret variables.
- [ ] `/cmd` accepts `"r+"` submissions, returns `/cmd/<id>`, supports `status`, `output`, `wait`, and `ctl` (`kill`), and terminates remaining jobs on shutdown.
- [ ] `/proc/` exposes only session-owned PIDs with `status`, `args`, `cwd`, `fd`, `output`, `wait`, `ctl`, `note`, `notepg`, and rejects foreign PIDs with `FileNotFoundError`.
- [ ] `/srv/` is strictly read-only.
- [ ] Custom extensions mount under `/mnt/<ns>/` and cannot override reserved namespaces (`fs`, `dev`, `env`, `cmd`, `proc`, `net`, `srv`, `mnt`, `doc`, `mcp`, `skills`, `inbox`, `ext`).

In Rio, these invariants are verified continuously by `tests/test_rio_oafs.py`, `specs/rio_vfs.py`, `specs/cmd_jobs.py`, `specs/net_vfs.py`, `specs/extensions.py`, and `tests/lean/RioAgent.lean`.
