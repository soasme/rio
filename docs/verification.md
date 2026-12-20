# Formal Verification

Rio validates its runtime contracts, protocol state machines, and grading invariants with two complementary formal layers: **Temporal Typing** (checked statically by [Tanny](https://tanny.julin.ai/)) and **Lean 4** behavior models.

## Temporal Typing (`specs/` + `src/rio/tools.py`)

[Temporal Typing](https://temporal-typing.julin.ai/) declares TLA+ state machines and function contracts directly in Python type annotations. Run Tanny from the repository root:

```bash
uv run tanny check src/rio/tools.py src/rio/extensions/config.py specs
```

Tanny explores every reachable state of all models without executing user code:

| Model | Target | Checked invariants & liveness properties |
| --- | --- | --- |
| `src/rio/tools.py::timeout_model` | `timeout_ok` | `1 <= timeout <= 86400` across all boundary integers |
| `src/rio/tools.py::window_model` | `window` | Middle truncation slice bounds (`0 <= head <= tail <= size`, shown bytes `<= limit`, full file when `size <= limit`) |
| `src/rio/extensions/config.py::toggled_model` | `toggled` (`rio ext enable\|disable`) | Enabling lists the extension exactly once, disabling removes every copy, and other entries keep their order |
| `specs/codemode_call.py::codemode_call_model` | `rio.tools.run_code` | `std=False` always; mounts happen before exec; elapsed bounded by timeout; worker closed and `/tmp` removed on exit, kill, or crash; every call terminates |
| `specs/rio_vfs.py::rio_vfs_model` | `rio.vfs.RioVfs` | Reading `/` or `/mnt/mcp/` never connects eagerly; only message files (`/cmd/clone`, `ctl`, `/net` control files, MCP and extension tools) are writable; a written message runs once |
| `specs/cmd_jobs.py::cmd_jobs_model` | `rio.cmd.CmdManager` | Inferno `cmd(3)` commands bound elapsed by timeout, kill process groups on timeout, `kill`, or close, leave zero orphans, and always terminate |
| `specs/security_hardening.py::security_hardening_model` | `rio.mcp_client`, `rio.shellenv`, `rio.acp` | `<cwd>/.mcp.json` is loaded; ACP session secrets never touch disk; `/cmd/` subprocesses never observe filtered secrets; token-gated Unix socket closes cleanly |
| `specs/hooks_snapshots.py::hook_gate_model`, `snapshot_rollback_model`, `snapshot_refs_model` | `rio.hooks`, `rio.snapshots` | Repo hooks are never loaded and failing `pre_*` hooks block execution; snapshot rollback never overwrites unforced post-run conflicts or deletes ignored files; concurrent snapshot refs lose no records or finalizes and pruning keeps the newest N |
| `specs/inbox_events.py::inbox_events_model` | `rio.inbox`, `rio.mcp_client`, `rio.mcp` | Queued human/MCP events are piggybacked at most once, eventually delivered under fairness, and closing unregisters `run.json` |
| `specs/extensions.py::extension_lifecycle_model` | `rio.extensions` | Repo extensions are never auto-loaded, reserved `/` VFS namespaces are protected, `before_*` guards fail closed, continuations stay bounded, and shutdown is idempotent |
| `specs/agent_run.py::no_prior_file_model`, `prior_file_model` | `rio.cli._run`, `launch` | Launch files written only while working and always restored on exit or interrupt; OSC 7501 reports exact 2-state lifecycle; every pending tool call is answered or run ends |
| `specs/meter.py::meter_model` | `rio.meter.Meter` | A message repeated across stream events is counted once; the token total never double-counts and every event is read |
| `specs/watchdog.py::watchdog_model` | `rio.watchdog`, `rio.api.run`, `rio.acp` | The watchdog never stops a running call, stops only after the idle limit, and eventually stops a CLI that makes no more calls |
| `specs/resume.py::resume_model` | `rio.api.run(resume=...)`, `rio.mcp.Server` | A resumed run keeps one agent session and run dir, only a run that isn't running is resumed, output files are never overwritten, and every launch finishes |
| `specs/verify.py::verify_model` | `rio.api.run(verify=...)` | A run ends `done` only when the last check passed, fails only after every fix, and always ends |
| `specs/cmd_notify.py::cmd_notify_model` | `rio.cmd.CmdManager` (`ctl notify`) | Output is flushed before one `end` event, `end` follows the exit, no output follows `end`, and an exiting command is always reported |
| `packages/rio-sandbox/specs/proxy_grants.py::proxy_grants_model` | `rio_sandbox.proxy`, `Policy.for_workspace` (plugin) | With a host list, commands connect only through the proxy and only to hosts the user listed or granted; a repository's request grants nothing until the user approves it |
| `packages/rio-web/src/rio_web/policy.py::{serves,may_post,route}_model` | `rio_web.policy` (plugin, inline contracts) | A read needs a loopback `Host` and the token; a send or stop also needs the token header and the page's `Origin`; a running session gets a steer, a claimed one is busy, only an idle one starts a turn |
| `packages/rio-waste-check/src/rio_waste_check/rules.py::{streak,unchanged_reads}_model` | `rio_waste_check.rules` (plugin, inline contracts) | A failed call adds one to the errors in a row and a passing one ends them; a write to a file resets its read count, which otherwise grows by one per read |
| `packages/rio-web/specs/web.py::access_model`, `turns_model` | `rio_web.WebServer` through `policy` (plugin) | No foreign or DNS-rebinding page reads a session or sends, steers, or stops a run; with two tabs sending in any order while the agent starts and ends, at most one turn runs per session, no message goes to an agent not yet reading, and (liveness) every claim is released
| `packages/rio-web/ui/src/turn.ts::turnModel`, `modeModel`, `stopModel` | the rio-web page's `Turn`, `mode`, `stops` (TypeScript, plugin) | Text a step follows folds into the work as narration, never the answer; Copy shows only once a turn ends; every live turn ends (liveness); a message starts a chat, steers a running agent, or follows up, and Stop shows only for a running run this page started |
| `packages/rio-memory/specs/memory.py::memory_model` | `rio_memory.write_note` (plugin) | A write replaces or (empty) deletes a note; a new note is refused at `MAX_NOTES`, so the count never exceeds it |
| `packages/rio-subagents/src/rio_subagents/lifecycle.py::{may,ended,may_start}_model` | `rio_subagents.lifecycle` (plugin, inline contracts) | Settings and `run` only before the start, `steer` only while running, a result only after the end, nothing once dropped; a cancelled run ends `killed`; a start keeps the running and nesting limits |
| `packages/rio-subagents/specs/subagents.py::subagent_model` | `rio_subagents.Pool` through `lifecycle` (plugin) | Over every order of settings, run, steer, kill, shutdown, runner return, result read, and drop: settings frozen after `run`, steers reach only running subagents, a cancel before the end ends `killed`, the ending is announced exactly once after the end; and (liveness) a killed subagent ends and every ending is announced
| `packages/rio-sandbox/specs/secrets.py::secrets_model` | `rio_sandbox.proxy`, `command_env` (plugin) | A command's environment holds only a secret's placeholder; the real value goes only into intercepted HTTPS requests to the secret's hosts |
| `packages/rio-sandbox/specs/sandbox.py::sandbox_model` | `rio_sandbox` (plugin) | A command starts only inside an OS sandbox (fail closed); writes stay in allowed paths, denied paths are never read, and `"net": "deny"` opens no connection |
| `specs/mcp_server.py::mcp_server_model` | `rio.mcp.serve` | One reply per request in arrival order; notifications get no reply; every request is answered |
| `specs/mcp_client.py::mcp_client_model` | `rio.mcp_client.McpClient` | Only configured servers connect; lazy connect until called; `close()` disconnects all servers and stays closed |
| `specs/mcp_oauth.py::mcp_oauth_model` | `rio.mcp_oauth`, `rio.mcp_client` | At most one token fetch per HTTP 401 challenge (no retry loops); retry requires token; challenge resolves |
| `specs/mcp_tasks.py::mcp_tasks_model` | `rio.mcp_client._Connection._await_task` | A task call returns a result only when the remote task `completed`; `input_required` fails fast; an abandoned non-terminal task gets `tasks/cancel`; every call ends |
| `specs/mcp_skills.py::mcp_skills_full_model`, `mcp_skills_no_dir_model` | `rio.mcp_skills`, `rio.mcp_client` | `skills/list` requires extension capability; `resources/directory/read` requires `directoryRead: true`; skill read accepted only when byte size and SHA-256 digest match |
| `specs/acp_server.py::acp_server_model` | `rio.acp.Server` | `initialize` before sessions; single active prompt per session; `tool_call` / `tool_call_update` emitted only during an active turn; cancellation returns to `idle`; `close()` cleans sessions and closes the in-memory broker Unix socket |

## Lean 4 Behavior Models (`tests/lean/`)

Install [elan](https://github.com/leanprover/elan) and build the pinned Lean 4 toolchain:

```bash
cd tests/lean && lake build
```

| Module | Theorems |
| --- | --- |
| `RioAgent.lean` | MCP notifications get no reply, known methods (`initialize`, `server/discover`, `tools/*`, `skills/*`, `resources/*`, `rio/steer`) are answered and `tasks/*` is not found; only `python` is listed (`bash` and unknown tools are errors); distinct output files per call; only `/dev/null`, `/cmd/clone`, `/cmd/<n>/ctl`, `/net/{cs,dns,<proto>/clone,<proto>/<n>/{ctl,data}}`, `/mnt/mcp/<server>/<tool>`, and `/mnt/ext/<tool>` are writable in `/`; directory reads and `cmd(3)` `dir` stay inside their root; unread inbox events piggyback once; the `rio-sandbox` plugin denies a write unless the path is allowed and not denied, a repo grant keeps every host the base `net` permits and adds the granted ones, a secret is written only into an intercepted request to its hosts, a `rio-subagents` subagent starts only below the running and nesting limits, a `rio-memory` note name never contains `/`, and `rio-web` serves nothing without the token and loopback `Host`, posts nothing without the token header and its own origin, and never starts a second turn on a claimed session or steers an agent that is not running, and `rio-waste-check` resets a file's read count on a write and never counts it past the calls; module-name extensions are never resolved from the current directory; `ctl` accepts `notify` and a notify batch shows at most 50 lines; a reused run dir numbers the next call after every existing file; the watchdog never stops during a call and is off at limit 0; run meter metadata never alters the `python` tool result text; repo extensions are never auto-loaded; `<cwd>/.mcp.json` is loaded unless `--mcp-config` replaces it, default `env_policy` drops secrets, CRLF HTTP headers are rejected; failing `pre_*` hooks and crashing extension guards fail closed, reserved `/` namespaces are protected, extension continuations stay bounded, and snapshot conflicts block restore without `--force`; skill reads with a mismatched size or digest and ungated directory reads are rejected; session MCP name collisions rejected; ACP rejects sessions before `initialize` and gates tool updates on an active prompt and valid token; desktop CLI `PATH` fallback preserves user `PATH` priority; every agent CLI receives the `rio` MCP server |
| `RioCli.lean` | Bare `rio` exits 2; known `--agent` validation; OSC 7501 environment override beats TTY detection; 2-state lifecycle (`working` -> `done`/`error`/`idle`); exit codes (`0`, agent code, `1` missing CLI or a `--verify` check still failing, `130` interrupt); release checks run before publishing |
| `RioEvals.lean` | Timeouts, skipped tests, missing required tests, and zero exits without tests never pass grading; changed inputs or dropped trials block comparison; Git index staging/committing cannot hide file diffs; failed attempts contribute to cost and unknown usage is never treated as free |

## Scope and Limits

Temporal Typing and Lean models are independent behavioral specifications, not proofs extracted from CPython bytecode or OS syscalls. They verify protocol state machines, gating rules, and invariants; Python unit tests (`uv run pytest`) and isolated Docker evaluations cover real subprocess execution, network I/O, and failure paths.
