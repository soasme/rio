/- Independent behavior model of Rio's tool and its delivery to agent CLIs
(`rio.mcp`, `rio.agents`): one bash tool over MCP and the server in every launch.
Timeouts, shown output and the run lifecycle are checked with Tanny (`specs/`). -/
namespace RioAgent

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
