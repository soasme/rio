/- Behavioral model of the command line: dispatch, the human transcript, program
   status, provider selection, login, and release checks. Not terminal layout. -/
namespace RioCli

/-- After handling help, parsing requires a command before dispatch. -/
def requireCommand {α : Type} : Option α → Except Nat α
  | none => .error 2
  | some command => .ok command

theorem bare_rio_exits_two : requireCommand (none : Option String) = .error 2 := rfl

theorem selected_command_is_dispatched (command : String) :
    requireCommand (some command) = .ok command := rfl

/-- The human transcript routes each item: the conversation to stdout, harness lines
(meter, notes, errors) to stderr, so stdout stays the conversation. -/
inductive Item where
  | user | assistant | bash | meter | harness | error
  deriving DecidableEq, Repr

def toStdout : Item → Bool
  | .user | .assistant | .bash => true
  | _ => false

theorem meter_goes_to_stderr : toStdout .meter = false := rfl
theorem commands_go_to_stdout : toStdout .bash = true := rfl

/-- Long command output shows only its tail, with the hidden count. -/
def tailShown (limit : Nat) (out : List Char) : List Char :=
  if out.length ≤ limit then out else out.drop (out.length - limit)

theorem tail_is_bounded (limit : Nat) (out : List Char) :
    (tailShown limit out).length ≤ limit := by
  unfold tailShown
  split
  · assumption
  · simp only [List.length_drop]
    omega

-- OSC 7501 program status. The environment override wins over terminal detection.
def statusEnabled (override : Option Bool) (terminal : Bool) : Bool :=
  override.getD terminal

theorem override_forces_status (on terminal : Bool) :
    statusEnabled (some on) terminal = on := by rfl

theorem detection_without_override (terminal : Bool) :
    statusEnabled none terminal = terminal := by rfl

inductive Outcome where
  | succeeded
  | failed
  | interrupted
  deriving DecidableEq, Repr

-- A run reports `working`, then exactly one final state.
def reports : Outcome → List String
  | .succeeded => ["working", "done"]
  | .failed => ["working", "error"]
  | .interrupted => ["working", "idle"]

theorem run_starts_working (o : Outcome) : (reports o).head? = some "working" := by
  cases o <;> rfl

theorem run_reports_two_states (o : Outcome) : (reports o).length = 2 := by
  cases o <;> rfl

theorem interrupt_is_not_failure : reports .interrupted ≠ reports .failed := by decide

/-- Startup resolves only catalog entries. Invalid selection remains an error. -/
def resolveProvider (catalog : List (String × List String)) (name model : String) :
    Except String (String × String) :=
  match catalog.find? (fun entry => entry.1 == name) with
  | none => .error "unknown provider"
  | some entry =>
    if model ∈ entry.2 then .ok (name, model) else .error "unknown model"

theorem missing_provider_is_error (name model : String) :
    resolveProvider [] name model = .error "unknown provider" := rfl

theorem configured_model_is_selected (name model : String) :
    resolveProvider [(name, [model])] name model = .ok (name, model) := by
  simp [resolveProvider]

theorem invalid_model_does_not_choose_another_provider (name model : String) :
    resolveProvider [(name, [])] name model = .error "unknown model" := by
  simp [resolveProvider]

/-- Retired preferences are ignored while loading provider settings. -/
structure LegacyPreferences where
  defaultProvider : String
  defaultModel : String
  scopedModels : List (String × String)
  thinkingDefaults : List (String × String)
  inferenceProviders : List (String × String)

def loadPreferences (saved : LegacyPreferences) : String × String :=
  (saved.defaultProvider, saved.defaultModel)

theorem legacy_scopes_do_not_change_selection (saved : LegacyPreferences)
    (scopes : List (String × String)) :
    loadPreferences { saved with scopedModels := scopes } = loadPreferences saved := rfl

theorem migration_preserves_defaults (provider model : String)
    (scopes thinking routes : List (String × String)) :
    loadPreferences ⟨provider, model, scopes, thinking, routes⟩ = (provider, model) := rfl

theorem retired_preferences_do_not_change_selection (saved : LegacyPreferences)
    (thinking routes : List (String × String)) :
    loadPreferences { saved with thinkingDefaults := thinking, inferenceProviders := routes } =
      loadPreferences saved := rfl

/-- Startup uses an explicit supported level, otherwise preferred, catalog, then first. -/
def startupThinking (levels : List String) (preferred : String)
    (catalog override : Option String) : Except String (Option String) :=
  match override with
  | some level =>
    if level ∈ levels then .ok (some level) else .error "unsupported thinking level"
  | none => .ok (([preferred] ++ catalog.toList ++ ["medium"] ++ levels).find? (· ∈ levels))

theorem explicit_thinking_wins (levels : List String) (preferred level : String)
    (catalog : Option String) (h : level ∈ levels) :
    startupThinking levels preferred catalog (some level) = .ok (some level) := by
  simp [startupThinking, h]

theorem unsupported_explicit_thinking_is_error (levels : List String) (preferred level : String)
    (catalog : Option String) (h : level ∉ levels) :
    startupThinking levels preferred catalog (some level) =
      .error "unsupported thinking level" := by
  simp [startupThinking, h]

theorem no_levels_means_no_default_thinking (preferred : String) (catalog : Option String) :
    startupThinking [] preferred catalog none = .ok none := by
  simp [startupThinking]

/-- Saved settings hold preferences only; provider definitions come from the catalog. -/
inductive SettingsFile where
  | preferences (names : List String)
  | legacyProviders
  deriving DecidableEq, Repr

def loadProviders (catalog : List String) : SettingsFile → Except String (List String)
  | .preferences names => .ok (names.filter (· ∈ catalog))
  | .legacyProviders => .error "move providers[] to catalog.toml"

theorem loaded_providers_are_catalog_providers (catalog names loaded : List String)
    (h : loadProviders catalog (.preferences names) = .ok loaded) :
    ∀ name ∈ loaded, name ∈ catalog := by
  simp [loadProviders] at h
  subst h
  intro name hm
  simpa using (List.mem_filter.mp hm).2

theorem legacy_provider_definitions_are_rejected (catalog : List String) :
    loadProviders catalog .legacyProviders = .error "move providers[] to catalog.toml" := rfl

/-- The resolver alone decides when to refresh: only an expired credential is refreshed. -/
def resolveCredential (expired : Bool) (stored refreshed : Nat) : Nat :=
  if expired then refreshed else stored

theorem unexpired_credential_is_not_refreshed (stored refreshed : Nat) :
    resolveCredential false stored refreshed = stored := rfl

theorem expired_credential_is_refreshed (stored refreshed : Nat) :
    resolveCredential true stored refreshed = refreshed := rfl

/-- Login and subsequent requests use the same credential key without editing definitions. -/
def credentialKey (provider : String) (configured : Option String) : String :=
  configured.getD provider

theorem omitted_credential_key_uses_provider_name (provider : String) :
    credentialKey provider none = provider := rfl

theorem explicit_credential_key_is_preserved (provider key : String) :
    credentialKey provider (some key) = key := rfl

/-- Input validation precedes session creation. -/
def opensNewStore (cwdValid providerValid : Bool) : Bool := cwdValid && providerValid

theorem invalid_cwd_leaves_no_store (providerValid : Bool) :
    opensNewStore false providerValid = false := rfl

theorem invalid_provider_leaves_no_store (cwdValid : Bool) :
    opensNewStore cwdValid false = false := by simp [opensNewStore]

def exitCode : Outcome → Nat
  | .succeeded => 0
  | .failed => 1
  | .interrupted => 130

theorem runtime_failure_exits_one : exitCode .failed = 1 := rfl

theorem interrupt_exits_130 : exitCode .interrupted = 130 := rfl

/-- Login changes a preference without copying or modifying catalog definitions. -/
structure LoginSettings where
  defaultProvider : String
  preferences : List (String × String)
  extraKeys : List (String × String)
  catalog : List String

def loginDefault (settings : LoginSettings) (provider : String) : LoginSettings :=
  { settings with defaultProvider := provider }

theorem login_preserves_catalog (settings : LoginSettings) (provider : String) :
    (loginDefault settings provider).catalog = settings.catalog := rfl

theorem login_preserves_explicit_preferences (settings : LoginSettings) (provider : String) :
    (loginDefault settings provider).preferences = settings.preferences := rfl

theorem login_preserves_unknown_keys (settings : LoginSettings) (provider : String) :
    (loginDefault settings provider).extraKeys = settings.extraKeys := rfl

theorem login_sets_default (settings : LoginSettings) (provider : String) :
    (loginDefault settings provider).defaultProvider = provider := rfl

/-- Both API and individual compat keys resolve explicit model/provider data first. -/
def resolveProviderValue {α : Type} (fallback : α) (provider model : Option α) : α :=
  model.getD (provider.getD fallback)

theorem model_value_overrides_provider {α : Type} (fallback value : α)
    (provider : Option α) :
    resolveProviderValue fallback provider (some value) = value := rfl

theorem provider_value_overrides_default {α : Type} (fallback value : α) :
    resolveProviderValue fallback (some value) none = value := rfl

theorem missing_values_use_default {α : Type} (fallback : α) :
    resolveProviderValue fallback none none = fallback := rfl

inductive ProviderKind where
  | openaiCompatible | anthropic | openaiCodex | google | mistral

def defaultApi : ProviderKind → String
  | .openaiCompatible => "openai-completions"
  | .anthropic => "anthropic-messages"
  | .openaiCodex => "openai-codex-responses"
  | .google => "google-generative-ai"
  | .mistral => "mistral-conversations"

def resolveApi (kind : ProviderKind) (provider model : Option String) : String :=
  resolveProviderValue (defaultApi kind) provider model

theorem explicit_api_overrides_every_kind (kind : ProviderKind) (api : String) :
    resolveApi kind (some api) none = api := rfl

theorem model_api_overrides_every_kind (kind : ProviderKind) (provider : Option String)
    (api : String) :
    resolveApi kind provider (some api) = api := rfl

theorem omitted_api_uses_kind (kind : ProviderKind) :
    resolveApi kind none none = defaultApi kind := rfl

/-- Names and URLs carry identity/transport data, never compatibility policy. -/
structure ProviderCompat where
  name : String
  baseUrl : String
  providerValue : Option Bool
  modelValue : Option Bool

def resolveCompat (fallback : Bool) (config : ProviderCompat) : Bool :=
  resolveProviderValue fallback config.providerValue config.modelValue

theorem rename_or_relocate_preserves_compat (fallback : Bool) (config : ProviderCompat)
    (name baseUrl : String) :
    resolveCompat fallback { config with name := name, baseUrl := baseUrl } =
      resolveCompat fallback config := rfl

theorem explicit_false_overrides_true (config : ProviderCompat) :
    resolveCompat true { config with modelValue := some false } = false := rfl

/-- Release preparation refreshes models by default, before verification. -/
def releaseChecks (refreshModels : Option Bool) : List String :=
  (if refreshModels.getD true then ["refreshModels"] else []) ++ ["ruff", "mypy", "pytest", "lean"]

theorem release_refreshes_by_default :
    releaseChecks none = ["refreshModels", "ruff", "mypy", "pytest", "lean"] := rfl

theorem release_explicit_refresh_matches_default :
    releaseChecks (some true) = releaseChecks none := rfl

theorem release_can_skip_refresh_without_skipping_verification :
    releaseChecks (some false) = ["ruff", "mypy", "pytest", "lean"] := rfl

end RioCli
