/- Independent behavior model of Rio's agent loop (`rio.agent`, `rio.cli.run`):
one bash tool, a transcript the model may edit, a meter after every turn, and a
reply without a tool call ending the run. -/
namespace RioAgent

/-- One model response, reduced to what the loop decides on. -/
inductive Response where
  | error
  | reply (calls : Nat) (cutOff : Bool)
  deriving DecidableEq, Repr

inductive Status where
  | running
  | done
  | error
  deriving DecidableEq, Repr

structure Run where
  status : Status
  turns : Nat
  commands : Nat
  meters : Nat
  deriving DecidableEq, Repr

/-- The loop over scripted responses. A provider error stops with an error; a reply
without tool calls that was not cut off ends the run; anything else continues. -/
def loop (acc : Run) : List Response → Run
  | [] => acc
  | .error :: _ => { acc with status := .error, turns := acc.turns + 1 }
  | .reply calls cutOff :: rest =>
    let next := { acc with turns := acc.turns + 1, commands := acc.commands + calls,
                           meters := acc.meters + 1 }
    if calls = 0 ∧ cutOff = false then { next with status := .done } else loop next rest

def start : Run := { status := .running, turns := 0, commands := 0, meters := 0 }

theorem reply_without_call_ends (rest : List Response) :
    (loop start (.reply 0 false :: rest)).status = .done := by
  simp [loop, start]

theorem later_responses_are_not_requested_after_the_end (rest : List Response) :
    loop start (.reply 0 false :: rest) = loop start [.reply 0 false] := by
  simp [loop, start]

theorem tool_calls_continue (n : Nat) (rest : List Response) :
    loop start (.reply (n + 1) false :: rest)
      = loop { start with turns := 1, commands := n + 1, meters := 1 } rest := by
  simp [loop, start]

theorem cut_off_reply_continues (calls : Nat) (rest : List Response) :
    loop start (.reply calls true :: rest)
      = loop { start with turns := 1, commands := calls, meters := 1 } rest := by
  simp [loop, start]

theorem provider_error_stops (rest : List Response) :
    (loop start (.error :: rest)).status = .error := by
  simp [loop, start]

/-- Every completed turn appends exactly one meter item. -/
theorem one_meter_per_completed_turn (acc : Run) (responses : List Response)
    (h : acc.meters = acc.turns) (noError : Response.error ∉ responses) :
    (loop acc responses).meters = (loop acc responses).turns := by
  induction responses generalizing acc with
  | nil => simpa [loop] using h
  | cons r rest ih =>
    cases r with
    | error => simp at noError
    | reply calls cutOff =>
      simp only [List.mem_cons, not_or] at noError
      by_cases hc : calls = 0 ∧ cutOff = false
      · simp [loop, hc, h]
      · simp only [loop, hc, ite_false]
        exact ih _ (by simp [h]) noError.2

example : loop start [.reply 2 false, .reply 1 true, .reply 0 false]
    = { status := .done, turns := 3, commands := 3, meters := 3 } := by decide

/-- The transcript file as the loop sees it before each request. -/
inductive Disk (α : Type) where
  | unchanged
  | edited (items : List α)
  | invalid
  deriving Repr

structure Transcript (α : Type) where
  items : List α
  savedLen : Nat
  notes : Nat

/-- Adopt the model's edit; items appended since the last save follow it. -/
def adopt {α : Type} (t : Transcript α) : Disk α → Transcript α
  | .unchanged => t
  | .edited items => { t with items := items ++ t.items.drop t.savedLen, savedLen := items.length }
  | .invalid => { t with notes := t.notes + 1 }

theorem unchanged_transcript_is_sent_as_is {α : Type} (t : Transcript α) :
    adopt t .unchanged = t := rfl

theorem edit_replaces_saved_items {α : Type} (items : List α) (saved : Nat) (notes : Nat)
    (edited : List α) :
    (adopt { items := items, savedLen := saved, notes := notes } (.edited edited)).items
      = edited ++ items.drop saved := rfl

theorem edit_without_new_items_is_sent_verbatim {α : Type} (items edited : List α) (n : Nat) :
    (adopt { items := items, savedLen := items.length, notes := n } (.edited edited)).items
      = edited := by
  simp [adopt]

theorem invalid_edit_keeps_items_and_reports {α : Type} (t : Transcript α) :
    (adopt t .invalid).items = t.items ∧ (adopt t .invalid).notes = t.notes + 1 :=
  ⟨rfl, rfl⟩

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

/-- Project instructions: an explicit path wins, else AGENTS.md in the working directory. -/
def agentsMd (explicit : Option String) (cwdHasAgents : Bool) (cwd : String) : Option String :=
  match explicit with
  | some path => some path
  | none => if cwdHasAgents then some (cwd ++ "/AGENTS.md") else none

theorem explicit_agents_md_wins (path cwd : String) (has : Bool) :
    agentsMd (some path) has cwd = some path := rfl

theorem missing_agents_md_is_optional (cwd : String) : agentsMd none false cwd = none := rfl

/-- Resume continues a session; a finished one needs a new message. -/
def resume (status : Status) (task : Option String) : Except String (Option String) :=
  match status, task with
  | .done, none => .error "The session is done; give a TASK to continue it"
  | _, task => .ok task

theorem done_session_needs_a_task : (resume .done none).toBool = false := rfl

theorem task_continues_any_session (status : Status) (task : String) :
    resume status (some task) = .ok (some task) := by
  cases status <;> rfl

theorem interrupted_session_continues_without_task :
    resume .running none = .ok none := rfl

end RioAgent
