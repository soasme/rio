/- Independent behavior model of Rio's Small Python codemode tool, MCP server/client,
ACP v1 server, and CLI launchers (`rio.mcp`, `rio.mcp_client`, `rio.acp`, `rio.agents`).
Timeouts, shown output, codemode cleanup, MCP client/server, ACP turns, and the run
lifecycle are checked with Tanny (`specs/`). -/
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

/-- The server lists exactly one codemode tool (`python`); bash and other names are tool errors. -/
def tools : List String := ["python"]

def callError (name : String) (timeoutOk : Bool) : Bool := !(name ∈ tools ∧ timeoutOk)

theorem only_python_is_listed : tools = ["python"] := rfl
theorem bash_is_not_exposed (ok : Bool) : callError "bash" ok = true := by
  cases ok <;> decide
theorem unknown_tool_is_an_error (ok : Bool) : callError "edit" ok = true := by
  cases ok <;> decide
theorem valid_python_call_runs : callError "python" true = false := by decide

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

/-- ACP requires `initialize` before any session method. -/
def acpSessionAllowed (initialized : Bool) : Bool := initialized

theorem acp_rejects_session_before_init : acpSessionAllowed false = false := rfl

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

end RioAgent
