/- Independent behavior model of Rio's tool and its delivery to agent CLIs
(`rio.tools`, `rio.mcp`, `rio.agents`, `rio.cli.launch`): one bash tool over MCP,
model-chosen timeouts, bounded output, and launch files restored afterwards. -/
namespace RioAgent

/-- A command's timeout is the model's choice within fixed bounds. -/
def maxTimeout : Nat := 86400

def validTimeout (t : Int) : Bool := 1 ≤ t ∧ t ≤ maxTimeout

theorem zero_timeout_is_rejected : validTimeout 0 = false := by decide
theorem one_day_is_allowed : validTimeout 86400 = true := by decide
theorem over_one_day_is_rejected : validTimeout 86401 = false := by decide

/-- Shown output keeps the head and tail halves; the rest stays in the output file. -/
def shown {α : Type} (limit : Nat) (out : List α) : List α × Nat :=
  if out.length ≤ limit then (out, 0)
  else (out.take (limit / 2) ++ out.drop (out.length - limit / 2), out.length - limit)

theorem short_output_is_unchanged {α : Type} (limit : Nat) (out : List α)
    (h : out.length ≤ limit) : shown limit out = (out, 0) := by
  simp [shown, h]

theorem shown_output_is_bounded {α : Type} (limit : Nat) (out : List α) :
    (shown limit out).1.length ≤ limit := by
  unfold shown
  split
  · assumption
  · simp only [List.length_append, List.length_take, List.length_drop]
    omega

/-- MCP messages, reduced to what the server decides on. -/
inductive Message where
  | notification
  | request (method : String)
  | unparsable
  deriving DecidableEq, Repr

inductive Reply where
  | none
  | result
  | methodNotFound
  | parseError
  deriving DecidableEq, Repr

def methods : List String := ["initialize", "ping", "tools/list", "tools/call"]

def reply : Message → Reply
  | .notification => .none
  | .unparsable => .parseError
  | .request m => if m ∈ methods then .result else .methodNotFound

theorem notifications_get_no_reply : reply .notification = .none := rfl
theorem tool_calls_are_answered : reply (.request "tools/call") = .result := by decide
theorem unknown_methods_are_errors : reply (.request "resources/list") = .methodNotFound := by
  decide
theorem bad_json_is_a_parse_error : reply .unparsable = .parseError := rfl

/-- The server lists exactly one tool; any other name is a tool error, not a crash. -/
def tools : List String := ["bash"]

def callError (name : String) (timeoutOk : Bool) : Bool := !(name ∈ tools ∧ timeoutOk)

theorem only_bash_is_listed : tools = ["bash"] := rfl
theorem unknown_tool_is_an_error (ok : Bool) : callError "edit" ok = true := by
  cases ok <;> decide
theorem valid_bash_call_runs : callError "bash" true = false := by decide

/-- Each call keeps its full output in its own numbered file. -/
def outputFiles (calls : Nat) : List Nat := List.range' 1 calls

theorem one_file_per_call (calls : Nat) : (outputFiles calls).length = calls := by
  simp [outputFiles]

theorem files_are_distinct (calls : Nat) : (outputFiles calls).Nodup := by
  simpa [outputFiles] using List.nodup_range' (s := 1) (n := calls)

/-- Launch writes its files, runs the CLI, then restores each path:
the previous content comes back and a file that did not exist is removed. -/
def restore (before : Option String) (_during : String) : Option String := before

theorem replaced_file_is_restored (mine rio : String) : restore (some mine) rio = some mine := rfl
theorem created_file_is_removed (rio : String) : restore none rio = none := rfl

/-- Every launcher gives the CLI the rio server; Claude additionally gets only rio's bash. -/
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

end RioAgent
