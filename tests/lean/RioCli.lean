/- Behavioral model of the command line: dispatch, program status, exit codes,
   and release checks. Not terminal layout or the agent CLIs themselves. -/
namespace RioCli

/-- After handling help, parsing requires a command before dispatch. -/
def requireCommand {α : Type} : Option α → Except Nat α
  | none => .error 2
  | some command => .ok command

theorem bare_rio_exits_two : requireCommand (none : Option String) = .error 2 := rfl

theorem selected_command_is_dispatched (command : String) :
    requireCommand (some command) = .ok command := rfl

/-- `--agent` accepts only known CLIs; argparse rejects anything else with status 2. -/
def agents : List String := ["claude", "codex", "gemini", "agy"]

def selectAgent (name : String) : Except Nat String :=
  if name ∈ agents then .ok name else .error 2

theorem claude_is_known : selectAgent "claude" = .ok "claude" := by simp [selectAgent, agents]
theorem unknown_agent_exits_two : selectAgent "cursor" = .error 2 := by
  simp [selectAgent, agents]

/-- `--format` defaults to `compact` and accepts only `compact` or `json`. -/
def outputFormats : List String := ["compact", "json"]

def selectFormat (name : String) : Except Nat String :=
  if name ∈ outputFormats then .ok name else .error 2

theorem compact_is_known_format : selectFormat "compact" = .ok "compact" := by
  simp [selectFormat, outputFormats]

theorem json_is_known_format : selectFormat "json" = .ok "json" := by
  simp [selectFormat, outputFormats]

theorem unknown_format_exits_two : selectFormat "yaml" = .error 2 := by
  simp [selectFormat, outputFormats]

/-- In `json` mode, `rio run` emits structured records on stdout instead of `Run:` on stderr. -/
def emitsJsonSummary (fmt : String) : Bool := fmt == "json"
def emitsStderrRunLine (fmt : String) : Bool := fmt == "compact"

theorem format_outputs_are_disjoint (fmt : String) (h : fmt ∈ outputFormats) :
    emitsJsonSummary fmt ≠ emitsStderrRunLine fmt := by
  simp [outputFormats] at h
  rcases h with rfl | rfl <;> decide

/-- Ephemeral thinking/progress block: active only in `compact` human mode,
    never in `json` mode even when forced via environment override. -/
def progressEnabled (override : Option Bool) (terminal : Bool) (fmt : String) : Bool :=
  if fmt == "compact" then override.getD terminal else false

theorem json_mode_never_enables_progress (override : Option Bool) (terminal : Bool) :
    progressEnabled override terminal "json" = false := rfl

theorem progress_override_wins_in_compact (on terminal : Bool) :
    progressEnabled (some on) terminal "compact" = on := rfl

theorem progress_uses_tty_in_compact (terminal : Bool) :
    progressEnabled none terminal "compact" = terminal := rfl

/-- Customizable final output footer: `RIO_FINAL_OUTPUT` > config > default
    `{session} | {tokens} | {cost} | {duration}`. Empty string suppresses the footer. -/
def defaultFinalOutput : String := "{session} | {tokens} | {cost} | {duration}"

def resolveFinalOutput (envOverride configTemplate : Option String) : String :=
  match envOverride with
  | some s => s
  | none => configTemplate.getD defaultFinalOutput

theorem default_footer_is_session_tokens_cost_duration :
    resolveFinalOutput none none = "{session} | {tokens} | {cost} | {duration}" := rfl

theorem env_footer_overrides_config (env cfg : String) :
    resolveFinalOutput (some env) (some cfg) = env := rfl

theorem empty_env_footer_disables_output (cfg : Option String) :
    resolveFinalOutput (some "") cfg = "" := rfl

/-- CLI UI selection for `rio run`: extensions can replace the entire human-mode UI,
    while `--format=json` and `RIO_PROGRESS=0` always keep UI disabled. -/
inductive UiMode where
  | none
  | defaultUi
  | customUi
  deriving DecidableEq, Repr

def selectCliUi (fmt : String) (override : Option Bool) (terminal : Bool)
    (hasCustom : Bool) : UiMode :=
  if fmt != "compact" then
    .none
  else if override == some false then
    .none
  else if hasCustom then
    .customUi
  else if override.getD terminal then
    .defaultUi
  else
    .none

theorem json_mode_never_enables_ui (override : Option Bool) (terminal hasCustom : Bool) :
    selectCliUi "json" override terminal hasCustom = .none := rfl

theorem progress_zero_disables_custom_ui (terminal hasCustom : Bool) :
    selectCliUi "compact" (some false) terminal hasCustom = .none := rfl

theorem custom_ui_replaces_default_in_compact (terminal : Bool) :
    selectCliUi "compact" none terminal true = .customUi := rfl

/-- Extension UI registration is single-owner unless the existing UI opts into `replaceable`. -/
structure UiSlot where
  owner : String
  replaceable : Bool
  deriving DecidableEq, Repr

def registerUi (current : Option UiSlot) (owner : String) (replaceable : Bool) :
    Except String UiSlot :=
  match current with
  | none => .ok { owner, replaceable }
  | some slot =>
    if slot.owner == owner || slot.replaceable then
      .ok { owner, replaceable }
    else
      .error "conflict"

theorem non_replaceable_ui_rejects_other_owner (a b : String) (h : a ≠ b) :
    registerUi (some { owner := a, replaceable := false }) b false = .error "conflict" := by
  simp [registerUi, h]

theorem replaceable_ui_allows_override (a b : String) (rep : Bool) :
    registerUi (some { owner := a, replaceable := true }) b rep =
      .ok { owner := b, replaceable := rep } := by
  simp [registerUi]

theorem same_owner_may_replace_ui (a : String) (rep1 rep2 : Bool) :
    registerUi (some { owner := a, replaceable := rep1 }) a rep2 =
      .ok { owner := a, replaceable := rep2 } := by
  simp [registerUi]

-- OSC 7501 program status. The environment override wins over terminal detection.
def statusEnabled (override : Option Bool) (terminal : Bool) : Bool :=
  override.getD terminal

theorem override_forces_status (on terminal : Bool) :
    statusEnabled (some on) terminal = on := by rfl

theorem detection_without_override (terminal : Bool) :
    statusEnabled none terminal = terminal := by rfl

/-- How a launched agent CLI ended, from Rio's side. -/
inductive Outcome where
  | exited (code : Nat)
  | missing
  | interrupted
  deriving DecidableEq, Repr

-- A run reports `working`, then exactly one final state.
def reports : Outcome → List String
  | .exited 0 => ["working", "done"]
  | .exited _ => ["working", "error"]
  | .missing => ["working", "error"]
  | .interrupted => ["working", "idle"]

theorem run_starts_working (o : Outcome) : (reports o).head? = some "working" := by
  cases o with
  | exited c => cases c <;> rfl
  | _ => rfl

theorem run_reports_two_states (o : Outcome) : (reports o).length = 2 := by
  cases o with
  | exited c => cases c <;> rfl
  | _ => rfl

/-- Rio exits with the agent's own code; a missing CLI is 1 and an interrupt is 130. -/
def exitCode : Outcome → Nat
  | .exited code => code
  | .missing => 1
  | .interrupted => 130

theorem agent_exit_code_is_kept (code : Nat) : exitCode (.exited code) = code := rfl
theorem missing_cli_exits_one : exitCode .missing = 1 := rfl
theorem interrupt_exits_130 : exitCode .interrupted = 130 := rfl
theorem interrupt_is_not_failure : reports .interrupted ≠ reports .missing := by decide

/-- Release preparation verifies everything before it publishes. -/
def releaseChecks (publish : Bool) : List String :=
  ["lock", "ruff", "format", "ty", "pytest", "tanny", "lean"] ++
    (if publish then ["commit", "tag", "push"] else [])

theorem release_verifies_before_publishing :
    (releaseChecks true).take 7 = releaseChecks false := rfl

end RioCli
