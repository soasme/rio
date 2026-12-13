/** A session's chat items, folded into turns through `Turn` (turn.ts). */

import { Turn } from "./turn";

/** One item of `/api/s/RUN/stream`, as `rio_web.chat` writes it. */
export interface Item {
  role: "user" | "assistant" | "thinking" | "tool" | "result" | "error";
  text?: string;
  delta?: boolean;
  id?: string;
  name?: string;
  input?: string;
  output?: string;
  ts?: string;
}

/** A step of the work: narration, thinking, or a tool call and its output. */
export type Step =
  | { kind: "note"; text: string }
  | { kind: "thought"; text: string }
  | { kind: "tool"; id: string; name: string; input: string; output?: string };

export interface TurnView {
  key: number;
  user?: string;
  turn: Turn;
  steps: Step[];
  answer: string;
  errors: string[];
  start?: number;
  end?: number;
  /** The current step, in words. */
  latest: string;
}

/** What a step does, in words: Rio's tool is Python over files. */
export function describe(name: string, input: string): string {
  const cmd = input.match(/open\(\s*f?["']\/cmd\/([^"']+)["']/);
  if (cmd) return "Running " + cmd[1];
  const write = input.match(/open\(\s*f?["']([^"']+)["']\s*,\s*["'][wa]/);
  if (write) return "Editing " + write[1];
  const net = input.match(/open\(\s*f?["']\/net\/([^"']+)["']/);
  if (net) return "Fetching " + net[1];
  const read = input.match(/open\(\s*f?["']([^"']+)["']/);
  if (read) return "Reading " + read[1];
  return name === "python" ? "Running Python" : "Using " + name;
}

export function clock(ms: number): string {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return s + "s";
  const m = Math.floor(s / 60);
  return m < 60 ? `${m}m ${s % 60}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

function newView(key: number, user?: string, ts?: string): TurnView {
  return { key, user, turn: new Turn(), steps: [], answer: "", errors: [], start: ts ? Date.parse(ts) : undefined, latest: "" };
}

/** The turns of `items`. The last one is live while `running`; every other has ended. */
export function fold(items: readonly Item[], running: boolean): TurnView[] {
  const out: TurnView[] = [];
  const tools = new Map<string, Step & { kind: "tool" }>();
  let cur: TurnView | undefined;
  const end = (v: TurnView | undefined) => {
    if (v && v.turn.live) v.turn.end();
  };
  for (const item of items) {
    if (item.role === "user") {
      end(cur);
      cur = newView(out.length, item.text ?? "", item.ts);
      out.push(cur);
      continue;
    }
    if (!cur) {
      cur = newView(out.length, undefined, item.ts);
      out.push(cur);
    }
    const v = cur;
    if (item.ts) {
      const at = Date.parse(item.ts);
      if (v.start === undefined) v.start = at;
      v.end = at;
    }
    if (!v.turn.live) continue; // the run ended this turn; nothing follows in it
    if (item.role === "assistant") {
      const text = item.text ?? "";
      v.answer = v.turn.pending && v.answer ? v.answer + (item.delta ? "" : "\n\n") + text : text;
      v.turn.write();
    } else if (item.role === "thinking" || item.role === "tool") {
      if (v.turn.pending) {
        v.steps.push({ kind: "note", text: v.answer });
        v.latest = v.answer.trim().split("\n")[0] ?? "";
        v.answer = "";
      }
      v.turn.step(item.role === "tool");
      if (item.role === "thinking") {
        v.steps.push({ kind: "thought", text: item.text ?? "" });
        v.latest = "Thinking";
      } else {
        const name = (item.name ?? "tool").replace(/^mcp__rio__/, "");
        const step = { kind: "tool" as const, id: item.id ?? "", name, input: item.input ?? "" };
        v.steps.push(step);
        tools.set(step.id, step);
        v.latest = describe(name, step.input);
      }
    } else if (item.role === "result") {
      const step = tools.get(item.id ?? "");
      if (step) step.output = item.output ?? "";
    } else if (item.role === "error") {
      v.errors.push(item.text ?? "");
    }
  }
  if (!running) end(cur);
  return out;
}

/** The work line's words: "Working · 39s" and the current step, or "Worked for 1m 47s" and "4 steps". */
export function workLine(v: TurnView, now: number): { what: string; detail: string } {
  if (v.turn.live) {
    const took = v.start === undefined ? "" : " · " + clock(now - v.start);
    return { what: "Working" + took, detail: v.latest };
  }
  const took = v.start === undefined ? "" : " for " + clock((v.end ?? v.start) - v.start);
  const n = v.turn.tools;
  return { what: (n ? "Worked" : "Thought") + took, detail: n ? `${n} ${n === 1 ? "step" : "steps"}` : "" };
}
