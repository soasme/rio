/**
 * One turn of a chat as the page shows it: the user's message, one folded
 * line for the agent's work, then the answer.
 *
 * Rio works a task through on its own, so the page shows the answer, not each
 * call. Text the agent writes and then follows with a step (a tool call, or
 * thinking) was narration: it folds into the work line, never the answer.
 * Copy appears only once the turn ends, on the text that ended it.
 *
 * The page runs this class: `thread.ts` feeds each turn's items through it.
 *
 * Expected:
 *     turnModel: PASS
 *     modeModel: PASS
 *     stopModel: PASS
 */

import {
  action,
  contract,
  fairness,
  implies,
  init,
  invariant,
  leadsTo,
  Model,
  prime,
  property,
  type Pure,
  requires,
  spec,
  type State,
  unchanged,
  weakFairness,
} from "temporal-typing";

@spec({
  init: init((s: Turn) => s.live && !s.pending && s.tools === 0 && s.notes === 0),
  copyOnceEnded: invariant((s: Turn) => implies(s.copies, !s.live)),
  workShownOnceStepped: invariant((s: Turn) => implies(s.tools > 0 || s.notes > 0, s.worked)),
  fair: fairness((s: Turn) => weakFairness(s.end())),
  ends: property((s: Turn) => leadsTo(s.live, !s.live)),
})
export class Turn {
  /** The agent is still on this turn. */
  live: State<boolean> = true;
  /** Text written since the last step: the answer, if no step follows. */
  pending: State<boolean> = false;
  /** Tool calls: the "N steps" of the work line. */
  tools: State<number> = 0;
  /** Narration: text a step followed, folded into the work. */
  notes: State<number> = 0;
  /** Thinking, or a step, was shown: there is a work line. */
  stepped: State<boolean> = false;

  /** The agent writes text. */
  @requires((s: Turn) => s.live)
  @action((s: Turn) => prime(s.pending) && unchanged(s.tools) && unchanged(s.notes) && unchanged(s.stepped))
  write(): void {
    this.pending = true;
  }

  /** The agent thinks (`tool` false) or calls a tool: text before it was narration. */
  @requires((s: Turn, _tool: boolean) => s.live)
  @action(
    (s: Turn, tool: boolean) =>
      !prime(s.pending) &&
      prime(s.stepped) &&
      prime(s.notes) === (s.pending ? s.notes + 1 : s.notes) &&
      prime(s.tools) === (tool ? s.tools + 1 : s.tools),
  )
  step(tool: boolean): void {
    if (this.pending) this.notes += 1;
    this.pending = false;
    this.stepped = true;
    if (tool) this.tools += 1;
  }

  /** The run ends, or the user's next message starts another turn. */
  @requires((s: Turn) => s.live)
  @action((s: Turn) => !prime(s.live) && unchanged(s.pending) && unchanged(s.tools) && unchanged(s.notes))
  end(): void {
    this.live = false;
  }

  /** The page shows the work line. */
  get worked(): Pure<boolean> {
    return this.stepped;
  }

  /** The page offers Copy on the answer. */
  get copies(): Pure<boolean> {
    return !this.live && this.pending;
  }
}

// An ended turn takes no step: the next message starts a new one.
export const turnModel = new Model(Turn, {
  stateConstraint: (s: Turn) => s.tools <= 2 && s.notes <= 2,
  checkDeadlock: false,
});

/** What the composer's message does: start a chat, steer the running agent, or follow up. */
export type Mode = "new" | "steer" | "follow";

export const mode = contract(
  {
    ensures: [
      (result: Mode, chat: boolean, running: boolean) =>
        (result === "new") === !chat && (result === "steer") === (chat && running),
    ],
  },
  function mode(chat: boolean, running: boolean): Mode {
    if (!chat) return "new";
    return running ? "steer" : "follow";
  },
);

/** Stop is offered only for a run this page started that is still running. */
export const stops = contract(
  { ensures: [(result: boolean, running: boolean, ours: boolean) => result === (running && ours)] },
  function stops(running: boolean, ours: boolean): boolean {
    return running && ours;
  },
);

export const modeModel = new Model(mode);
export const stopModel = new Model(stops);
