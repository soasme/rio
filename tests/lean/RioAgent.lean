/- Independent behavior model of Rio's Small Python codemode tool, MCP server/client,
ACP v1 server, and CLI launchers (`rio.mcp`, `rio.mcp_client`, `rio.acp`, `rio.agents`).
Timeouts, shown output, codemode cleanup, MCP client/server, ACP turns, and the run
lifecycle are checked with Tanny (`specs/`). -/
namespace RioAgent

/-- MCP messages, reduced to what the server decides on. -/
inductive Message where
  | notification
  | steerNotification
  | request (method : String)
  | unparsable
  deriving DecidableEq, Repr

inductive Reply where
  | none
  | result
  | methodNotFound
  | parseError
  deriving DecidableEq, Repr

def methods : List String :=
  ["initialize", "server/discover", "ping", "tools/list", "tools/call",
   "skills/list", "skills/get", "resources/list", "resources/templates/list", "resources/read",
   "resources/directory/read",
   "rio/steer"]

def reply : Message → Reply
  | .notification => .none
  | .steerNotification => .none
  | .unparsable => .parseError
  | .request m => if m ∈ methods then .result else .methodNotFound

theorem notifications_get_no_reply : reply .notification = .none := rfl
theorem steer_notifications_get_no_reply : reply .steerNotification = .none := rfl
theorem tool_calls_are_answered : reply (.request "tools/call") = .result := by decide
theorem unknown_methods_are_errors : reply (.request "prompts/list") = .methodNotFound := by
  decide
theorem bad_json_is_a_parse_error : reply .unparsable = .parseError := rfl

/-- The server always lists `python` plus any opt-in extension `direct` tools;
    built-ins like `bash` and unregistered names remain errors. -/
def coreTools : List String := ["python"]
def exposedTools (directExtTools : List String) : List String := coreTools ++ directExtTools

def callError (directExtTools : List String) (name : String) (timeoutOk : Bool) : Bool :=
  !(name ∈ exposedTools directExtTools ∧ timeoutOk)

theorem python_is_always_listed (direct : List String) : "python" ∈ exposedTools direct := by
  simp [exposedTools, coreTools]
theorem bash_is_not_exposed_without_ext (ok : Bool) : callError [] "bash" ok = true := by
  cases ok <;> decide
theorem unknown_tool_is_an_error (ok : Bool) : callError [] "edit" ok = true := by
  cases ok <;> decide
theorem valid_python_call_runs (direct : List String) : callError direct "python" true = false := by
  simp [callError, exposedTools, coreTools]

/-- Each call keeps its full output in its own numbered file. -/
def outputFiles (calls : Nat) : List Nat := List.range' 1 calls

theorem one_file_per_call (calls : Nat) : (outputFiles calls).length = calls := by
  simp [outputFiles]

theorem files_are_distinct (calls : Nat) : (outputFiles calls).Nodup := by
  simpa [outputFiles] using List.nodup_range' (s := 1) (n := calls)

/-- Session MCP servers cannot collide with already-configured server names. -/
def mergeSessionServers (configured session : List String) : Option (List String) :=
  if session.any configured.contains then none else some (configured ++ session)

theorem collision_is_rejected :
    mergeSessionServers ["docs"] ["docs", "extra"] = none := by decide

/-- ACP requires `initialize` before any session method, and only forwards
    `tool_call` / `tool_call_update` events while a prompt is active and authenticated. -/
def acpSessionAllowed (initialized : Bool) : Bool := initialized

theorem acp_rejects_session_before_init : acpSessionAllowed false = false := rfl

def acpToolEventAllowed (active validToken validKind : Bool) : Bool :=
  active && validToken && validKind

theorem acp_tool_event_blocked_when_idle (tok kind : Bool) :
    acpToolEventAllowed false tok kind = false := rfl

theorem acp_tool_event_requires_token (active kind : Bool) :
    acpToolEventAllowed active false kind = false := by cases active <;> rfl

/-- ACP config options: `thought_level` is accepted only for agents supporting that level. -/
def thinkingAllowed : String → String → Bool
  | "claude", lvl => lvl ∈ ["default", "low", "medium", "high", "xhigh", "max"]
  | "codex", lvl => lvl ∈ ["default", "low", "medium", "high", "xhigh"]
  | "agy", lvl => lvl ∈ ["default", "low", "medium", "high", "xhigh", "max"]
  | _, _ => false

theorem codex_rejects_max_thinking : thinkingAllowed "codex" "max" = false := by decide
theorem gemini_rejects_thinking (lvl : String) : thinkingAllowed "gemini" lvl = false := rfl
theorem claude_accepts_max_thinking : thinkingAllowed "claude" "max" = true := by decide

/-- Desktop CLI PATH fallback appends standard bin dirs after the user's explicit PATH
    so user-chosen binaries are never shadowed. -/
def fallbackPath (userPath fallbackDirs : List String) : List String :=
  userPath ++ fallbackDirs

theorem fallback_preserves_user_path_priority (first : String) (rest fallback : List String) :
    (fallbackPath (first :: rest) fallback).head? = some first := rfl

/-- MCP Tasks (`io.modelcontextprotocol/tasks`): `rio mcp` answers every `tools/call`
    inline and serves no `tasks/*` methods; only rio's MCP client polls tasks. -/
theorem server_has_no_task_methods :
    reply (.request "tasks/get") = .methodNotFound ∧
    reply (.request "tasks/cancel") = .methodNotFound ∧
    reply (.request "tasks/update") = .methodNotFound := by decide

/-- MCP Skills (`io.modelcontextprotocol/skills`): a size or digest mismatch rejects
    the read, and `resources/directory/read` requires `directoryRead = true`. -/
def skillReadAccepted (serverCap sizeMatches digestMatches : Bool) : Bool :=
  serverCap && sizeMatches && digestMatches

theorem tampered_skill_is_rejected (cap sizeOk : Bool) :
    skillReadAccepted cap sizeOk false = false := by cases cap <;> cases sizeOk <;> rfl

theorem resized_skill_is_rejected (cap digestOk : Bool) :
    skillReadAccepted cap false digestOk = false := by cases cap <;> cases digestOk <;> rfl

def dirReadAllowed (skillsCap dirCap : Bool) : Bool := skillsCap && dirCap

theorem dir_read_requires_flag (skillsCap : Bool) :
    dirReadAllowed skillsCap false = false := by cases skillsCap <;> rfl

/-- Plan 9 OAFS v1 virtual paths: only `/dev/null`, `/cmd`, `/cmd/<id>/ctl`,
    `/proc/<pid>/{ctl,note,notepg}`, `/net/{cs,dns,<proto>/clone,<proto>/<id>/{ctl,data}}`,
    `/mnt/mcp/<server>/<tool>`, `/mnt/inbox*`, and `/mnt/ext/<tool>` are writable;
    all discovery, dev (except null), env, srv, mnt index, status, output, wait,
    proc/net inspection, inbox reads, doc, and skill paths are read-only. -/
inductive VfsPath where
  | root | fs | devRead | devNullWrite | envRead | cmdRead | cmdSubmit | cmdCtl
  | procRead | procCtl | procNote | netRead | netWrite | srvRead | mntIndex
  | mcpIndex | mcpServer | mcpTool | skills | doc
  | inboxRead | inboxWrite | extRead | extWrite
  deriving DecidableEq, Repr

def vfsWritable : VfsPath → Bool
  | .devNullWrite => true
  | .cmdSubmit => true
  | .cmdCtl => true
  | .procCtl => true
  | .procNote => true
  | .netWrite => true
  | .mcpTool => true
  | .inboxWrite => true
  | .extWrite => true
  | _ => false

theorem only_writable_vfs_paths :
    vfsWritable .root = false ∧
    vfsWritable .fs = false ∧
    vfsWritable .devRead = false ∧
    vfsWritable .envRead = false ∧
    vfsWritable .cmdRead = false ∧
    vfsWritable .procRead = false ∧
    vfsWritable .netRead = false ∧
    vfsWritable .srvRead = false ∧
    vfsWritable .mntIndex = false ∧
    vfsWritable .mcpIndex = false ∧
    vfsWritable .mcpServer = false ∧
    vfsWritable .skills = false ∧
    vfsWritable .doc = false ∧
    vfsWritable .inboxRead = false ∧
    vfsWritable .extRead = false ∧
    vfsWritable .devNullWrite = true ∧
    vfsWritable .cmdSubmit = true ∧
    vfsWritable .cmdCtl = true ∧
    vfsWritable .procCtl = true ∧
    vfsWritable .procNote = true ∧
    vfsWritable .netWrite = true ∧
    vfsWritable .mcpTool = true ∧
    vfsWritable .inboxWrite = true ∧
    vfsWritable .extWrite = true := by decide

/-- Plan 9 `/proc/` isolation: only session-owned PIDs may be inspected or controlled. -/
def procPidAllowed (sessionPids : List Nat) (pid : Nat) : Bool := pid ∈ sessionPids

theorem foreign_pid_is_rejected : procPidAllowed [101, 102] 1 = false := by decide
theorem owned_pid_is_allowed : procPidAllowed [101, 102] 101 = true := by decide

/-- Plan 9 `/net/` policy: disabled networking or metadata targets (without opt-in) are blocked. -/
def netTargetAllowed (enabled allowMetadata isMetadata : Bool) : Bool :=
  enabled && (!isMetadata || allowMetadata)

theorem net_blocks_metadata_by_default (enabled : Bool) :
    netTargetAllowed enabled false true = false := by cases enabled <;> rfl
theorem net_disabled_blocks_all (allowMeta isMeta : Bool) :
    netTargetAllowed false allowMeta isMeta = false := by rfl

/-- Steering & MCP event inbox: an unread event is piggybacked onto a tool result once
    (`unread → delivered`), and subsequent drains do not re-emit already-delivered events. -/
inductive EventPhase where
  | unread | delivered | acked
  deriving DecidableEq, Repr

def piggybackStep : EventPhase → (Bool × EventPhase)
  | .unread => (true, .delivered)
  | .delivered => (false, .delivered)
  | .acked => (false, .acked)

theorem piggyback_delivers_once :
    (piggybackStep .unread).1 = true ∧
    (piggybackStep (piggybackStep .unread).2).1 = false := by decide

/-- The phase is stored in the Maildir: `new/` is unread, `cur/<name>:2,` delivered,
    `cur/<name>:2,S` acked. A fresh inbox on the same run dir reads the phase back. -/
inductive MaildirEntry where
  | new | cur (seen : Bool)
  deriving DecidableEq, Repr

def phaseOf : MaildirEntry → EventPhase
  | .new => .unread
  | .cur false => .delivered
  | .cur true => .acked

def entryOf : EventPhase → MaildirEntry
  | .unread => .new
  | .delivered => .cur false
  | .acked => .cur true

theorem restarted_inbox_does_not_redeliver (p : EventPhase) :
    (piggybackStep (phaseOf (entryOf (piggybackStep p).2))).1 = false := by
  cases p <;> decide

theorem rio_steer_request_is_answered : reply (.request "rio/steer") = .result := by decide

/-- Security boundaries: repo `.mcp.json` is never auto-loaded, default `env_policy`
    drops secret-named variables (`*KEY*`, `*SECRET*`, `*TOKEN*`), and HTTP URLs with
    userinfo or headers with CR/LF are rejected. -/
def loadUserAndSessionOnly (userServers _repoServers sessionServers : List String) : List String :=
  userServers ++ sessionServers

theorem repo_mcp_config_is_ignored (user repo₁ repo₂ session : List String) :
    loadUserAndSessionOnly user repo₁ session = loadUserAndSessionOnly user repo₂ session := rfl

def envPassed (dropSecrets isSecret : Bool) : Bool := !(dropSecrets && isSecret)

theorem default_env_policy_drops_secrets : envPassed true true = false := rfl

def headerAllowed (validToken hasCrLf : Bool) : Bool := validToken && !hasCrLf

theorem crlf_header_is_rejected (validToken : Bool) :
    headerAllowed validToken true = false := by cases validToken <;> rfl

/-- User-only lifecycle hooks (`pre_cmd`, `pre_mcp`) block execution when they fail;
    workspace snapshot restore blocks on post-run conflicts unless forced. -/
def hookAllows (prePassed : Bool) : Bool := prePassed

theorem pre_hook_failure_blocks_execution : hookAllows false = false := rfl

def snapshotRestoreAllowed (hasConflict force : Bool) : Bool := !hasConflict || force

theorem snapshot_conflict_blocks_restore_without_force :
    snapshotRestoreAllowed true false = false := rfl

theorem snapshot_force_overrides_conflict (hasConflict : Bool) :
    snapshotRestoreAllowed hasConflict true = true := by cases hasConflict <;> rfl

/-- Extension API (v1): repo extensions are never auto-loaded, reserved OAFS VFS
    namespaces cannot be overridden, `before_*` guards fail closed on block or error,
    and `run_end` continuations stay bounded. -/
def loadUserExtensionsOnly (userExts _repoExts explicitExts : List String) : List String :=
  userExts ++ explicitExts

theorem ext_never_loads_from_repo (user repo₁ repo₂ explicit : List String) :
    loadUserExtensionsOnly user repo₁ explicit = loadUserExtensionsOnly user repo₂ explicit := rfl

def reservedVfsNamespaces : List String :=
  ["fs", "dev", "env", "cmd", "proc", "net", "srv", "mnt", "doc", "mcp", "skills", "inbox", "ext"]

def canMountVfs (ns : String) : Bool := !(ns ∈ reservedVfsNamespaces)

theorem ext_reserved_vfs_protected :
    canMountVfs "fs" = false ∧
    canMountVfs "dev" = false ∧
    canMountVfs "env" = false ∧
    canMountVfs "cmd" = false ∧
    canMountVfs "proc" = false ∧
    canMountVfs "net" = false ∧
    canMountVfs "srv" = false ∧
    canMountVfs "mnt" = false ∧
    canMountVfs "doc" = false ∧
    canMountVfs "mcp" = false ∧
    canMountVfs "skills" = false ∧
    canMountVfs "inbox" = false ∧
    canMountVfs "ext" = false ∧
    canMountVfs "plan" = true := by decide

def extGuardAllows (returnedBlock raisedError : Bool) : Bool := !returnedBlock && !raisedError

theorem ext_guard_fails_closed_on_error (blocked : Bool) :
    extGuardAllows blocked true = false := by cases blocked <;> rfl

def nextContinuation (iter maxCont : Nat) (wantsContinue : Bool) : Nat :=
  if wantsContinue && iter < maxCont then iter + 1 else iter

theorem ext_continuation_bounded (iter maxCont : Nat) (wants : Bool) (h : iter ≤ maxCont) :
    nextContinuation iter maxCont wants ≤ maxCont := by
  unfold nextContinuation
  split
  · rename_i hc
    have hlt : iter < maxCont := by
      simp [Bool.and_eq_true] at hc
      exact hc.2
    omega
  · exact h

/-- Every launcher gives the CLI the rio server; Claude additionally gets only rio's python. -/
structure Launch where
  hasRioServer : Bool
  builtinsOff : Bool

def launchFor : String → Launch
  | "claude" => ⟨true, true⟩
  | "codex" => ⟨true, true⟩
  | "gemini" => ⟨true, true⟩
  | _ => ⟨true, false⟩  -- agy: no documented switch for built-in tools

theorem every_agent_gets_rio (name : String) : (launchFor name).hasRioServer = true := by
  unfold launchFor
  split <;> rfl

theorem agy_keeps_its_builtins : (launchFor "agy").builtinsOff = false := rfl


/-! ## Codemode `open()` routing

Paths are modelled as segment lists. A path under `cwd` always reaches the workspace,
even when `cwd` itself sits under an OAFS root (WSL `/mnt/c/...`). -/

def oafsRoots : List String := ["fs", "dev", "env", "cmd", "proc", "net", "srv", "mnt", "doc"]

def routesToVfs (cwd path : List String) : Bool :=
  if cwd ≠ [] ∧ cwd.isPrefixOf path then false
  else match path with
    | [] => true
    | root :: _ => root ∈ oafsRoots

theorem isPrefixOf_self_append (xs ys : List String) : xs.isPrefixOf (xs ++ ys) = true := by
  induction xs with
  | nil => rfl
  | cons x xs ih => simp [ih]

theorem workspace_wins_over_vfs (cwd rest : List String) (h : cwd ≠ []) :
    routesToVfs cwd (cwd ++ rest) = false := by
  simp [routesToVfs, h, isPrefixOf_self_append]

theorem wsl_workspace_and_mnt :
    routesToVfs ["mnt", "c", "proj"] ["mnt", "c", "proj", "x.py"] = false ∧
    routesToVfs ["mnt", "c", "proj"] ["mnt", "mcp"] = true ∧
    routesToVfs ["home", "u"] ["cmd"] = true := by
  decide

/-! ## 9P2000 walk (`rio.ninep.Session.t_walk`)

A walk binds the longest prefix of names that are not `""`, `.`, `..`, or contain `/`,
so a walked fid never names a traversal segment. -/

def walkNameOk (name : String) : Bool :=
  name ≠ "" && name ≠ "." && name ≠ ".." && !name.contains '/'

def walked (names : List String) : List String := names.takeWhile walkNameOk

theorem walked_names_are_clean (names : List String) :
    ∀ n ∈ walked names, walkNameOk n = true := by
  induction names with
  | nil => simp [walked]
  | cons x xs ih =>
    intro n h
    unfold walked at h ih
    by_cases hx : walkNameOk x = true
    · simp only [List.takeWhile, hx, List.mem_cons] at h
      rcases h with rfl | h
      · exact hx
      · exact ih n h
    · simp [List.takeWhile, hx] at h

theorem walk_stops_at_dotdot :
    walked ["fs", "..", "etc"] = ["fs"] := by simp [walked, walkNameOk, List.takeWhile]

end RioAgent
