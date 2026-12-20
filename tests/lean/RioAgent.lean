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
   "skills/list", "skills/get", "resources/list", "resources/read", "resources/directory/read",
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

/-- Run meter lives in out-of-band metadata (`meter.json` / `rawOutput`), never
    appended to the `python` tool result text shown to the model. -/
structure ToolUpdate where
  text : List String
  meter : Option String
  deriving DecidableEq

def finishToolCall (result : List String) (meter : Option String) : ToolUpdate :=
  { text := result, meter := meter }

theorem meter_never_alters_tool_result (result : List String) (meter : Option String) :
    (finishToolCall result meter).text = result := rfl

theorem meter_attaches_as_metadata (result : List String) (m : String) :
    (finishToolCall result (some m)).meter = some m := rfl

/-- The watchdog stops a CLI only when it is on, no call runs, and the idle limit passed. -/
def shouldStop (busy : Bool) (idle limit : Nat) : Bool :=
  limit > 0 && !busy && idle ≥ limit

theorem watchdog_never_stops_a_call (idle limit : Nat) : shouldStop true idle limit = false := by
  simp [shouldStop]

theorem watchdog_off_at_zero (busy : Bool) (idle : Nat) : shouldStop busy idle 0 = false := by
  simp [shouldStop]

theorem watchdog_waits_for_limit (busy : Bool) (idle limit : Nat) (h : idle < limit) :
    shouldStop busy idle limit = false := by
  simp [shouldStop]; omega

/-- A new `rio mcp` in a reused run dir numbers calls after the highest file on disk,
    so a resumed run or a later ACP turn never overwrites earlier output. -/
def nextCall (existing : List Nat) : Nat := existing.foldr max 0 + 1

theorem le_foldr_max : ∀ (xs : List Nat) (n : Nat), n ∈ xs → n ≤ xs.foldr max 0
  | [], _, h => by cases h
  | a :: t, n, h => by
    rcases List.mem_cons.mp h with rfl | ht
    · exact Nat.le_max_left _ _
    · exact Nat.le_trans (le_foldr_max t n ht) (Nat.le_max_right _ _)

theorem next_call_is_new (existing : List Nat) : nextCall existing ∉ existing := by
  intro h
  have := le_foldr_max existing _ h
  simp only [nextCall] at this
  omega

theorem fresh_run_starts_at_one : nextCall [] = 1 := rfl

/-- `/cmd/n/ctl` verbs; `notify` streams the command into the inbox. -/
def ctlVerbs : List String := ["dir", "exec", "kill", "notify"]

theorem notify_is_a_ctl_verb : "notify" ∈ ctlVerbs := by decide
theorem unknown_ctl_verb_is_rejected : "frob" ∉ ctlVerbs := by decide

/-- One notify event shows at most 50 of a burst's lines; the rest stay in `data`. -/
def shownLines (burst : Nat) : Nat := min burst 50

theorem notify_batch_is_bounded (burst : Nat) : shownLines burst ≤ 50 := Nat.min_le_right _ _
theorem small_batch_is_whole (burst : Nat) (h : burst ≤ 50) : shownLines burst = burst :=
  Nat.min_eq_left h

/-- An extension named by module is searched on `sys.path` without the current directory. -/
def moduleSearchPath (sysPath : List String) (cwd : String) : List String :=
  sysPath.filter (· ≠ cwd)

theorem cwd_is_never_searched (sysPath : List String) (cwd : String) :
    cwd ∉ moduleSearchPath sysPath cwd := by
  simp [moduleSearchPath]

/-- `rio-sandbox` plugin: a command may write a path only if some allowed root contains
    it and no denied root does (denied paths win, as the later Seatbelt rule). -/
def sandboxWrite (allowed denied : List String) (path : String) : Bool :=
  allowed.any (fun root => root.isPrefixOf path) && !denied.any (fun root => root.isPrefixOf path)

theorem sandbox_denied_wins (allowed denied : List String) (path root : String)
    (h : root ∈ denied) (hp : root.isPrefixOf path = true) :
    sandboxWrite allowed denied path = false := by
  have : denied.any (fun r => r.isPrefixOf path) = true := List.any_eq_true.mpr ⟨root, h, hp⟩
  simp [sandboxWrite, this]

theorem sandbox_nothing_allowed (denied : List String) (path : String) :
    sandboxWrite [] denied path = false := by
  simp [sandboxWrite]

/-- `rio-sandbox` `net`: everything, nothing, or a host list (`merge_net`, `host_allowed`). -/
inductive SandboxNet where
  | allow
  | deny
  | hosts (list : List String)

def sandboxPermits : SandboxNet → String → Bool
  | .allow, _ => true
  | .deny, _ => false
  | .hosts list, h => list.contains h

/-- A repo grant adds hosts; it never takes access away. -/
def mergeNet : SandboxNet → List String → SandboxNet
  | .allow, _ => .allow
  | .deny, [] => .deny
  | .deny, g => .hosts g
  | .hosts list, g => .hosts (list ++ g.filter (fun h => !list.contains h))

theorem merge_net_keeps_base (n : SandboxNet) (g : List String) (h : String)
    (hp : sandboxPermits n h = true) : sandboxPermits (mergeNet n g) h = true := by
  cases n with
  | allow => simp [mergeNet, sandboxPermits]
  | deny => simp [sandboxPermits] at hp
  | hosts list =>
    simp only [sandboxPermits, mergeNet, List.contains_append, Bool.or_eq_true] at hp ⊢
    exact Or.inl hp

theorem merge_net_adds_grant (n : SandboxNet) (g : List String) (h : String)
    (hg : h ∈ g) : sandboxPermits (mergeNet n g) h = true := by
  cases n with
  | allow => simp [mergeNet, sandboxPermits]
  | deny =>
    cases g with
    | nil => simp at hg
    | cons x xs => simp [mergeNet, sandboxPermits, hg]
  | hosts list =>
    by_cases hl : h ∈ list
    · simp [mergeNet, sandboxPermits, hl]
    · simp [mergeNet, sandboxPermits, hg, hl]

/-- `rio-sandbox` secrets: the proxy rewrites a request head only for a `CONNECT` it
    intercepts to a host the secret is scoped to (`_Handler.handle`, `inject`). -/
def injectFor (scope : List String) (connect : Bool) (host : String)
    (rewrite : String → String) (head : String) : String :=
  if connect && scope.contains host then rewrite head else head

theorem inject_unscoped_unchanged (scope : List String) (connect : Bool) (host : String)
    (rewrite : String → String) (head : String) (h : host ∉ scope) :
    injectFor scope connect host rewrite head = head := by
  simp [injectFor, h]

theorem inject_plain_http_unchanged (scope : List String) (host : String)
    (rewrite : String → String) (head : String) :
    injectFor scope false host rewrite head = head := by
  simp [injectFor]

/-- `rio-subagents` `Pool._start`: a subagent starts only below the running limit and the
    nesting limit. -/
def subagentMayStart (running limit parentDepth maxDepth : Nat) : Bool :=
  running < limit && parentDepth + 1 ≤ maxDepth

theorem subagent_start_keeps_bounds (running limit parentDepth maxDepth : Nat)
    (h : subagentMayStart running limit parentDepth maxDepth = true) :
    running + 1 ≤ limit ∧ parentDepth + 1 ≤ maxDepth := by
  simp [subagentMayStart] at h
  omega

/-- `rio-memory` note names: lowercase letters, digits, `-` and `.` only (`NAME_RE`),
    so a name never leaves the project's notes directory. -/
def noteNameChars (name : List Char) : Bool :=
  name.all (fun c => c.isLower || c.isDigit || c == '-' || c == '.')

theorem note_name_has_no_slash (name : List Char) (h : noteNameChars name = true) :
    '/' ∉ name := by
  intro hm
  have := List.all_eq_true.mp h '/' hm
  revert this
  decide

/-- `rio_waste_check.rules.unchanged_reads`: reads of a file since it last changed. -/
def wasteCheckUnchangedReads (prev : Nat) (read wrote : Bool) : Nat :=
  if wrote then 0 else if read then prev + 1 else prev

/-- `rio_waste_check.rules.streak`: errors in a row. -/
def wasteCheckStreak (prev : Nat) (error : Bool) : Nat :=
  if error then prev + 1 else 0

/-- A run's calls, each `(reads the file, writes it)`, folded from `n`. -/
def wasteCheckFold : List (Bool × Bool) → Nat → Nat
  | [], n => n
  | (r, w) :: rest, n => wasteCheckFold rest (wasteCheckUnchangedReads n r w)

theorem waste_check_write_starts_over (prev : Nat) (read : Bool) :
    wasteCheckUnchangedReads prev read true = 0 := by
  simp [wasteCheckUnchangedReads]

theorem waste_check_success_ends_streak (prev : Nat) : wasteCheckStreak prev false = 0 := by
  simp [wasteCheckStreak]

/-- A file is never counted more often than the calls that touched it. -/
theorem waste_check_reads_bounded_by_calls (calls : List (Bool × Bool)) (n : Nat) :
    wasteCheckFold calls n ≤ n + calls.length := by
  induction calls generalizing n with
  | nil => simp [wasteCheckFold]
  | cons c rest ih =>
    obtain ⟨r, w⟩ := c
    have h1 := ih (wasteCheckUnchangedReads n r w)
    have h2 : wasteCheckUnchangedReads n r w ≤ n + 1 := by
      unfold wasteCheckUnchangedReads
      split
      · omega
      · split <;> omega
    simp only [wasteCheckFold, List.length_cons]
    omega

/-- `rio_web.policy.serves`: a read needs the loopback `Host` and the token. -/
def webServes (hostLoopback tokenOk : Bool) : Bool := hostLoopback && tokenOk

/-- `rio_web.policy.may_post`: a change also needs the token header and this page's origin. -/
def webMayPost (hostLoopback cookieOk headerToken sameOrigin : Bool) : Bool :=
  webServes hostLoopback cookieOk && headerToken && sameOrigin

/-- `rio_web.policy.route`: where a chat message for one session goes. -/
inductive WebRoute | start | steer | busy
  deriving DecidableEq

def webRoute (active claimed : Bool) : WebRoute :=
  if active then .steer else if claimed then .busy else .start

theorem web_no_token_no_page (host : Bool) : webServes host false = false := by
  simp [webServes]

theorem web_rebinding_no_page (token : Bool) : webServes false token = false := by
  simp [webServes]

theorem web_no_header_no_post (host cookie origin : Bool) :
    webMayPost host cookie false origin = false := by
  simp [webMayPost]

theorem web_foreign_origin_no_post (host cookie header : Bool) :
    webMayPost host cookie header false = false := by
  simp [webMayPost]

/-- A claimed session never starts a second turn. -/
theorem web_claimed_never_starts (active : Bool) : webRoute active true ≠ .start := by
  cases active <;> simp [webRoute]

/-- A message is steered only to a running agent. -/
theorem web_steer_only_active (claimed : Bool) : webRoute false claimed ≠ .steer := by
  cases claimed <;> simp [webRoute]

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

/-- OAFS virtual paths: a write is a message only to `/dev/null`, `/cmd/clone`,
    `/cmd/<n>/ctl`, `/net/{cs,dns,<proto>/clone,<proto>/<n>/{ctl,data}}`,
    `/mnt/mcp/<server>/<tool>`, and `/mnt/ext/<tool>`; every other path is read-only. -/
inductive VfsPath where
  | root | dirListing | devRead | devNullWrite | envRead | cmdRead | cmdClone | cmdCtl
  | netRead | netWrite | mntIndex | mcpIndex | mcpServer | mcpTool | skills
  | inbox | extRead | extWrite
  deriving DecidableEq, Repr

def vfsWritable : VfsPath → Bool
  | .devNullWrite => true
  | .cmdClone => true
  | .cmdCtl => true
  | .netWrite => true
  | .mcpTool => true
  | .extWrite => true
  | _ => false

theorem only_writable_vfs_paths :
    vfsWritable .root = false ∧
    vfsWritable .dirListing = false ∧
    vfsWritable .devRead = false ∧
    vfsWritable .envRead = false ∧
    vfsWritable .cmdRead = false ∧
    vfsWritable .netRead = false ∧
    vfsWritable .mntIndex = false ∧
    vfsWritable .mcpIndex = false ∧
    vfsWritable .mcpServer = false ∧
    vfsWritable .skills = false ∧
    vfsWritable .inbox = false ∧
    vfsWritable .extRead = false ∧
    vfsWritable .devNullWrite = true ∧
    vfsWritable .cmdClone = true ∧
    vfsWritable .cmdCtl = true ∧
    vfsWritable .netWrite = true ∧
    vfsWritable .mcpTool = true ∧
    vfsWritable .extWrite = true := by decide

/-- Directory reads list only paths inside their root (workspace or per-call `/tmp`). -/
def listAllowed (root target : List String) : Bool := root.isPrefixOf target

theorem list_outside_root_is_rejected :
    listAllowed ["w"] ["etc"] = false ∧ listAllowed ["w"] ["w", "src"] = true := by decide

/-- Inferno `cmd(3)` `dir`: a command's working directory stays inside the workspace. -/
theorem cmd_dir_outside_workspace_is_rejected :
    listAllowed ["home", "u", "proj"] ["home", "u"] = false := by decide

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
  | unread | delivered
  deriving DecidableEq, Repr

def piggybackStep : EventPhase → (Bool × EventPhase)
  | .unread => (true, .delivered)
  | .delivered => (false, .delivered)

theorem piggyback_delivers_once :
    (piggybackStep .unread).1 = true ∧
    (piggybackStep (piggybackStep .unread).2).1 = false := by decide

/-- The phase is stored in the Maildir: `new/` is unread, `cur/<name>:2,` delivered.
    A fresh inbox on the same run dir reads the phase back. -/
inductive MaildirEntry where
  | new | cur
  deriving DecidableEq, Repr

def phaseOf : MaildirEntry → EventPhase
  | .new => .unread
  | .cur => .delivered

def entryOf : EventPhase → MaildirEntry
  | .unread => .new
  | .delivered => .cur

theorem restarted_inbox_does_not_redeliver (p : EventPhase) :
    (piggybackStep (phaseOf (entryOf (piggybackStep p).2))).1 = false := by
  cases p <;> decide

theorem rio_steer_request_is_answered : reply (.request "rio/steer") = .result := by decide

/-- MCP configs load from the user, then `--mcp-config` when given or else the
    project `<cwd>/.mcp.json`, then the session. -/
def loadMcpConfigs (user project explicit session : List String) : List String :=
  user ++ (if explicit.isEmpty then project else explicit) ++ session

theorem project_mcp_config_is_loaded_by_default (user project session : List String) :
    loadMcpConfigs user project [] session = user ++ project ++ session := rfl

theorem explicit_mcp_config_replaces_project
    (user project₁ project₂ explicit session : List String) (h : explicit ≠ []) :
    loadMcpConfigs user project₁ explicit session =
      loadMcpConfigs user project₂ explicit session := by
  cases explicit with
  | nil => exact absurd rfl h
  | cons x xs => rfl

/-- Security boundaries: default `env_policy`
    drops secret-named variables (`*KEY*`, `*SECRET*`, `*TOKEN*`), and HTTP URLs with
    userinfo or headers with CR/LF are rejected. -/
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
  ["dev", "env", "cmd", "net", "mnt", "tmp", "mcp", "skills", "inbox", "ext", "scratch"]

def canMountVfs (ns : String) : Bool := !(ns ∈ reservedVfsNamespaces)

theorem ext_reserved_vfs_protected :
    canMountVfs "dev" = false ∧
    canMountVfs "env" = false ∧
    canMountVfs "cmd" = false ∧
    canMountVfs "net" = false ∧
    canMountVfs "mnt" = false ∧
    canMountVfs "tmp" = false ∧
    canMountVfs "mcp" = false ∧
    canMountVfs "skills" = false ∧
    canMountVfs "inbox" = false ∧
    canMountVfs "ext" = false ∧
    canMountVfs "scratch" = false ∧
    canMountVfs "plan" = true := by decide

/-- Execution backend isolation: when an extension provides a workspace backend,
    the host workspace is never mounted directly into Small Python. -/
def mountsHostWorkspace (hasWorkspaceBackend : Bool) : Bool := !hasWorkspaceBackend

theorem workspace_backend_disables_host_mount :
    mountsHostWorkspace true = false := rfl

/-- The `os` and `os.path` modules list and test paths through the routing that `open()`
    uses, so a path is reachable from them exactly when `open()` can reach it. -/
def shimReaches (openReaches : Bool) : Bool := openReaches

theorem shim_reaches_nothing_open_denies : shimReaches false = false := rfl

/-- Replaceable built-in extensions yield to user extensions; two non-replaceable
    extensions claiming the same backend conflict. -/
def canRegisterCapability (sameOwner existingReplaceable newReplaceable : Bool) : Bool :=
  sameOwner || (existingReplaceable && !newReplaceable)

theorem non_replaceable_conflict_rejected :
    canRegisterCapability false false false = false := rfl

theorem user_replaces_builtin_extension :
    canRegisterCapability false true false = true := rfl

/-- Bounded `/mnt/scratch/` writes must stay within per-file and total byte caps. -/
def scratchWriteAllowed (fileBytes newTotal fileLimit totalLimit : Nat) : Bool :=
  fileBytes ≤ fileLimit && newTotal ≤ totalLimit

theorem oversized_scratch_file_rejected (total limit : Nat) :
    scratchWriteAllowed (limit + 1) total limit total = false := by
  simp [scratchWriteAllowed]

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

/-- `--format=json` passes each agent CLI's streaming JSON/JSONL flag; `compact` adds none. -/
def jsonStreamFlags (agent : String) (jsonMode : Bool) : List String :=
  if !jsonMode then []
  else match agent with
    | "claude" => ["--output-format", "stream-json", "--verbose"]
    | "codex" => ["--json"]
    | "gemini" => ["--output-format", "stream-json"]
    | "agy" => ["--output-format", "stream-json"]
    | _ => []

theorem compact_adds_no_json_flags (agent : String) :
    jsonStreamFlags agent false = [] := rfl

theorem every_supported_agent_has_json_flags :
    (jsonStreamFlags "claude" true).isEmpty = false ∧
    (jsonStreamFlags "codex" true).isEmpty = false ∧
    (jsonStreamFlags "gemini" true).isEmpty = false ∧
    (jsonStreamFlags "agy" true).isEmpty = false := by
  decide

theorem claude_json_requires_verbose :
    "--verbose" ∈ jsonStreamFlags "claude" true := by
  decide

/-- Stream-JSON envelope key emitted by each supported agent CLI. -/
inductive StreamEnvelope where
  | typeKey
  | eventKey
  deriving DecidableEq

def streamEnvelopeFor : String → Option StreamEnvelope
  | "claude" => some .typeKey
  | "codex" => some .typeKey
  | "gemini" => some .typeKey
  | "agy" => some .eventKey
  | _ => none

theorem every_supported_agent_has_stream_envelope :
    (streamEnvelopeFor "claude").isSome = true ∧
    (streamEnvelopeFor "codex").isSome = true ∧
    (streamEnvelopeFor "gemini").isSome = true ∧
    (streamEnvelopeFor "agy").isSome = true := by
  decide

theorem agy_uses_event_envelope :
    streamEnvelopeFor "agy" = some .eventKey := rfl

/-- `rio-web` workspace scoping: a session is visible iff it ran in `cwd` or is claimed. -/
def webInWorkspace (sameCwd claimed : Bool) : Bool :=
  sameCwd || claimed

theorem web_blocks_unclaimed_other_cwd :
    webInWorkspace false false = false := rfl

theorem web_allows_same_cwd_or_claimed (sameCwd claimed : Bool) :
    webInWorkspace sameCwd claimed = true ↔ sameCwd = true ∨ claimed = true := by
  cases sameCwd <;> cases claimed <;> simp [webInWorkspace]


/-! ## Codemode `open()` routing

Paths are modelled as segment lists. A path under `cwd` always reaches the workspace,
even when `cwd` itself sits under an OAFS root (WSL `/mnt/c/...`). -/

def oafsRoots : List String := ["dev", "env", "cmd", "net", "mnt"]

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

end RioAgent
