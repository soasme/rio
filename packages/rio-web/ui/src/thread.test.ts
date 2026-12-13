import assert from "node:assert/strict";
import { test } from "node:test";
import { describe, fold, type Item, workLine } from "./thread";
import { mode, stops } from "./turn";

const t = (s: number) => `2026-12-13T01:00:${String(s).padStart(2, "0")}+00:00`;
const items: Item[] = [
  { role: "user", text: "Fix the failing tests", ts: t(0) },
  { role: "assistant", text: "I'll run the tests first.", ts: t(1) },
  { role: "tool", id: "a", name: "mcp__rio__python", input: "print(open('/cmd/pytest -q').read())", ts: t(2) },
  { role: "result", id: "a", output: "2 failed", ts: t(5) },
  { role: "thinking", text: "slugify", ts: t(6) },
  { role: "tool", id: "b", name: "mcp__rio__python", input: "open('src/slug.py','w').write(x)", ts: t(7) },
  { role: "result", id: "b", output: "ok", ts: t(8) },
  { role: "assistant", text: "All tests pass.", ts: t(9) },
];

test("text a step follows is narration; the last text is the answer", () => {
  const [v] = fold(items, false);
  assert.ok(v);
  assert.equal(v.answer, "All tests pass.");
  assert.deepEqual(
    v.steps.map((s) => s.kind),
    ["note", "tool", "thought", "tool"],
  );
  assert.equal(v.turn.tools, 2);
  assert.ok(v.turn.copies);
  assert.deepEqual(workLine(v, 0), { what: "Worked for 9s", detail: "2 steps" });
});

test("a running turn shows the current step in words, and no Copy", () => {
  const [v] = fold(items.slice(0, 6), true);
  assert.ok(v && v.turn.live && !v.turn.copies);
  assert.equal(v.answer, "");
  assert.deepEqual(workLine(v, Date.parse(t(30))), { what: "Working · 30s", detail: "Editing src/slug.py" });
});

test("a new message ends the turn before it", () => {
  const turns = fold([...items, { role: "user", text: "and docs?", ts: t(20) }], true);
  assert.equal(turns.length, 2);
  assert.ok(!turns[0]?.turn.live && turns[0]?.turn.copies);
  assert.ok(turns[1]?.turn.live && !turns[1]?.turn.worked);
});

test("streamed deltas join; separate messages get a blank line", () => {
  const [v] = fold(
    [
      { role: "assistant", text: "Hel", delta: true },
      { role: "assistant", text: "lo", delta: true },
      { role: "assistant", text: "Bye" },
    ],
    false,
  );
  assert.equal(v?.answer, "Hello\n\nBye");
});

test("steps are described by what the code opens", () => {
  assert.equal(describe("python", "print(open('/cmd/make check').read())"), "Running make check");
  assert.equal(describe("python", "print(open('README.md').read())"), "Reading README.md");
  assert.equal(describe("python", "open('/net/https://x.io').read()"), "Fetching https://x.io");
  assert.equal(describe("python", "x = 1"), "Running Python");
  assert.equal(describe("Bash", ""), "Using Bash");
});

test("the composer's mode, and when Stop is offered", () => {
  assert.equal(mode(false, false), "new");
  assert.equal(mode(true, true), "steer");
  assert.equal(mode(true, false), "follow");
  assert.equal(stops(true, false), false);
  assert.equal(stops(true, true), true);
});
