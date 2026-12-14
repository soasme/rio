/** The rio-web page: sessions on the side, the chat, and the composer. */

import { type KeyboardEvent, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { api, type Changes, type Meter, type Session, type Sessions } from "./api";
import { type FileDiff, parseDiff } from "./diff";
import { Markdown } from "./markdown";
import { describe, type Item, fold, type Step, type TurnView, workLine } from "./thread";
import { mode, stops } from "./turn";

const IDEAS = ["Fix the failing tests", "Explain how this project is organized", "Review my uncommitted changes"];
const PLACEHOLDER = { new: "Ask Rio to do something", steer: "Add a note while Rio works", follow: "Ask a follow-up" };
const LABEL: Record<Session["state"], string> = {
  quiet: "Needs attention",
  failed: "Failed",
  running: "Running",
  stopped: "",
  done: "",
};

function age(iso: string): string {
  const t = Date.parse(iso);
  if (!t) return "Older";
  const days = (Date.now() - t) / 864e5;
  if (days < 1) return "Today";
  if (days < 2) return "Yesterday";
  if (days < 7) return "Previous 7 days";
  return days < 30 ? "Previous 30 days" : "Older";
}

const hashRun = () => location.hash.slice(1) || null;

const Spin = () => <span className="spin" />;

function Icon({ d, size = 20 }: { d: string; size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
      <path d={d} />
    </svg>
  );
}

function ToolStep({ step }: { step: Step & { kind: "tool" } }) {
  const first = step.input.split("\n").find((l) => l.trim()) ?? "";
  return (
    <details className="tool">
      <summary>
        {step.output === undefined && <Spin />}
        <span className="say">{describe(step.name, step.input)}</span>
        <span className="peek mono">{first}</span>
      </summary>
      <div className="body">
        {step.input && (
          <>
            <div className="lbl">Input</div>
            <pre>
              <code>{step.input}</code>
            </pre>
          </>
        )}
        {step.output !== undefined && (
          <>
            <div className="lbl">Output</div>
            <pre>
              <code>{step.output || "(empty)"}</code>
            </pre>
          </>
        )}
      </div>
    </details>
  );
}

function Copy({ text }: { text: string }) {
  const [done, setDone] = useState(false);
  const copy = () =>
    navigator.clipboard.writeText(text).then(
      () => {
        setDone(true);
        setTimeout(() => setDone(false), 1200);
      },
      () => undefined,
    );
  return (
    <div className="acts">
      <button onClick={copy}>{done ? "Copied" : "Copy"}</button>
    </div>
  );
}

/** How the run ended, under its last turn: only failures and stops need saying. */
function ending(s: Session | undefined): string {
  if (!s) return "";
  if (s.state === "stopped") return "Stopped";
  if (s.state === "failed") return s.returncode ? `Failed with exit code ${s.returncode}` : "Failed";
  return "";
}

function TurnBlock({ view, now, end }: { view: TurnView; now: number; end: string }) {
  const { turn } = view;
  const line = workLine(view, now);
  return (
    <>
      {view.user !== undefined && (
        <div className="msg user">
          <div className="b">{view.user}</div>
        </div>
      )}
      <div className="turn">
        {turn.worked && (
          <details className={"work" + (turn.live ? " live" : "")}>
            <summary>
              {turn.live && <Spin />}
              <span className="what">{line.what}</span>
              <span className="now">{line.detail}</span>
            </summary>
            <div className="steps">
              {view.steps.map((s, i) =>
                s.kind === "note" ? (
                  <div className="note" key={i}>
                    <Markdown text={s.text} />
                  </div>
                ) : s.kind === "thought" ? (
                  <div className="thought" key={i}>
                    {s.text}
                  </div>
                ) : (
                  <ToolStep step={s} key={i} />
                ),
              )}
            </div>
          </details>
        )}
        {view.answer && turn.pending && (
          <div className="msg assistant">
            <Markdown text={view.answer} />
          </div>
        )}
        {view.errors.map((e, i) => (
          <div className="msg err" key={i}>
            {e}
          </div>
        ))}
        {end && <div className={"ended " + (end === "Stopped" ? "stopped" : "failed")}>{end}</div>}
        {turn.copies && view.answer && <Copy text={view.answer} />}
      </div>
    </>
  );
}

function FileBlock({ f, open }: { f: FileDiff; open: boolean }) {
  return (
    <details className="file" open={open}>
      <summary>
        <span className="path mono">{f.path}</span>
        {f.add > 0 && <span className="add mono">+{f.add}</span>}
        {f.del > 0 && <span className="del mono">−{f.del}</span>}
      </summary>
      {f.note && <div className="fnote">{f.note}</div>}
      {f.lines.length > 0 && (
        <pre className="lines">
          {f.lines.map((l, i) => (
            <span key={i} className={l[0] === "+" ? "a" : l[0] === "-" ? "d" : l.startsWith("@@") ? "h" : ""}>
              {l}
            </span>
          ))}
        </pre>
      )}
    </details>
  );
}

function compactCount(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

function formatMeterParts(meter: Meter | null | undefined): string[] {
  if (!meter) return [];
  const parts: string[] = [];
  if (typeof meter.context_tokens === "number" && meter.context_tokens > 0) {
    parts.push(`ctx ${compactCount(meter.context_tokens)}`);
  }
  if (typeof meter.tokens === "number" && meter.tokens > 0) {
    parts.push(`${compactCount(meter.tokens)} tok`);
  }
  if (typeof meter.cost_usd === "number") {
    parts.push(`${meter.cost_estimated ? "~" : ""}$${meter.cost_usd.toFixed(2)}`);
  }
  return parts;
}

export function App() {
  const [sessions, setSessions] = useState<Session[]>([]);
  const [cwd, setCwd] = useState("");
  const [agents, setAgents] = useState<string[]>([]);
  const [run, setRun] = useState<string | null>(hashRun);
  const [items, setItems] = useState<Item[]>([]);
  const [running, setRunning] = useState(false);
  const [ours, setOurs] = useState(false);
  const [meter, setMeter] = useState<Meter | null>(null);
  const [changes, setChanges] = useState<Changes | null>(null);
  const [diffOpen, setDiffOpen] = useState(false);
  const [sideOpen, setSideOpen] = useState(false);
  const [sideHidden, setSideHidden] = useState(() => localStorage.getItem("rio.side") === "hidden");
  const [below, setBelow] = useState(false);
  const [note, setNote] = useState("");
  const [lost, setLost] = useState(false);
  const [text, setText] = useState("");
  const [agent, setAgent] = useState("");
  const [model, setModel] = useState("");
  const [now, setNow] = useState(Date.now());
  const scroller = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const stick = useRef(true);
  const modelInit = useRef(false);

  const turns = useMemo(() => fold(items, running), [items, running]);
  const composer = mode(run !== null, running);

  const refresh = useCallback(async () => {
    try {
      const d = await api<Sessions>("/api/sessions");
      setSessions(d.sessions);
      setCwd(d.cwd);
      setAgents(d.agents);
      setAgent((a) => a || d.default_agent || d.agents[0] || "");
      if (!modelInit.current) {
        modelInit.current = true;
        if (d.default_model) setModel(d.default_model);
      }
    } catch (e) {
      setNote((e as Error).message);
    }
  }, []);

  const loadDiff = useCallback(async (id: string) => {
    try {
      const d = await api<Changes>(`/api/s/${id}/diff`);
      setChanges((c) => (hashRun() === id ? d : c));
    } catch {
      /* the session may not be written yet */
    }
  }, []);

  const go = useCallback((id: string | null) => {
    history.pushState({ run: id }, "", id ? "#" + id : "#");
    setRun(id);
  }, []);

  useEffect(() => {
    void refresh();
    const t = setInterval(refresh, 5000);
    const pop = () => setRun(hashRun());
    window.addEventListener("popstate", pop);
    return () => {
      clearInterval(t);
      window.removeEventListener("popstate", pop);
    };
  }, [refresh]);

  // One stream per open session: the chat so far, then what the agent adds.
  useEffect(() => {
    setItems([]);
    setRunning(false);
    setOurs(false);
    setMeter(null);
    setChanges(null);
    setDiffOpen(false);
    setSideOpen(false);
    setNote("");
    setBelow(false);
    setLost(false);
    stick.current = true;
    if (!run) {
      box.current?.focus();
      return;
    }
    void loadDiff(run);
    const es = new EventSource(`/api/s/${run}/stream`);
    // Each connection, a reconnect too, starts with the whole chat: replace, then append.
    let fresh = true;
    es.onopen = () => {
      fresh = true;
      setLost(false);
    };
    // The browser retries a dropped stream by itself; a refused one stays closed.
    es.onerror = () => setLost(es.readyState === EventSource.CLOSED);
    es.onmessage = (e) => {
      const d = JSON.parse(e.data) as { items: Item[]; running: boolean; ours: boolean; meter?: Meter | null };
      const first = fresh;
      fresh = false;
      if (first) setItems(d.items);
      else if (d.items.length) setItems((prev) => [...prev, ...d.items]);
      setOurs(d.ours);
      setRunning(d.running);
      if ("meter" in d) setMeter(d.meter ?? null);
    };
    es.addEventListener("gone", () => {
      es.close();
      setItems((prev) => [...prev, { role: "error", text: "This session no longer exists." }]);
    });
    return () => es.close();
  }, [run, loadDiff]);

  // A turn that ends may have changed files; while one runs, its clock ticks.
  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running && run) void loadDiff(run);
    wasRunning.current = running;
    if (!running) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    const d = setInterval(() => diffOpen && run && loadDiff(run), 5000);
    return () => {
      clearInterval(t);
      clearInterval(d);
    };
  }, [running, run, diffOpen, loadDiff]);

  useLayoutEffect(() => {
    const el = scroller.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [turns]);

  useEffect(() => {
    const b = document.body.classList;
    b.toggle("home", !run);
    b.toggle("diff", diffOpen);
    b.toggle("open", sideOpen);
    b.toggle("hidden", sideHidden);
    localStorage.setItem("rio.side", sideHidden ? "hidden" : "shown");
  }, [run, diffOpen, sideOpen, sideHidden]);

  // A status note says its piece, then goes.
  useEffect(() => {
    if (!note) return;
    const t = setTimeout(() => setNote(""), 6000);
    return () => clearTimeout(t);
  }, [note]);

  useEffect(() => {
    const n = sessions.filter((s) => s.attention).length;
    document.title = n ? `(${n}) Rio` : "Rio";
  }, [sessions]);

  useEffect(() => {
    const key = (e: globalThis.KeyboardEvent) => {
      if (e.key === "Escape") {
        setDiffOpen(false);
        setSideOpen(false);
      }
      if ((e.metaKey || e.ctrlKey) && e.shiftKey && e.key.toLowerCase() === "o") {
        e.preventDefault();
        go(null);
      }
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, [go]);

  useLayoutEffect(() => {
    const t = box.current;
    if (!t) return;
    t.style.height = "auto";
    t.style.height = Math.min(t.scrollHeight, 220) + "px";
  }, [text]);

  const send = async () => {
    const body = text.trim();
    if (!body) return;
    setNote("");
    setText("");
    const req: Record<string, unknown> = { text: body, run_id: run };
    if (!run) Object.assign(req, { agent, model: model.trim() || null });
    try {
      const d = await api<{ route: string; run_id: string }>("/api/send", req);
      if (d.route === "steer") setNote("Sent to the running agent.");
      else if (!run) {
        await refresh();
        go(d.run_id);
      }
    } catch (e) {
      setText(body);
      setNote((e as Error).message);
    }
  };

  const stop = async () => {
    try {
      await api("/api/stop", { run_id: run });
      setNote("Stopping…");
    } catch (e) {
      setNote((e as Error).message);
    }
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void send();
    }
  };

  const session = sessions.find((s) => s.run_id === run);
  const files = changes ? parseDiff(changes.diff) : [];
  const add = files.reduce((n, f) => n + f.add, 0);
  const del = files.reduce((n, f) => n + f.del, 0);
  const attention = sessions.filter((s) => s.attention).length;

  let group = "";
  const list = sessions.map((s) => {
    const g = LABEL[s.state] || age(s.started_at);
    const head = g !== group ? <div className="group">{g}</div> : null;
    group = g;
    const tip = `${s.title}\n${s.cwd}${s.state === "stopped" ? "\nStopped" : s.returncode ? "\nexit " + s.returncode : ""}`;
    return (
      <div key={s.run_id}>
        {head}
        <button className={"item" + (s.run_id === run ? " on" : "")} title={tip} onClick={() => go(s.run_id)}>
          <span className={"dot " + s.state} />
          <span className="t">{s.title}</span>
        </button>
      </div>
    );
  });

  return (
    <>
      <div id="scrim" onClick={() => setSideOpen(false)} />
      <nav id="side">
        <header>
          <span className="brand">Rio</span>
          <button
            className="icon"
            title="Close sidebar"
            aria-label="Close sidebar"
            onClick={() => (matchMedia("(max-width:760px)").matches ? setSideOpen(false) : setSideHidden((h) => !h))}
          >
            <Icon d="M3 7a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3v10a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3ZM9 4v16" />
          </button>
        </header>
        <button id="new" onClick={() => go(null)}>
          <Icon size={18} d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" />
          New chat
        </button>
        <div id="attn">
          {attention ? `${attention} ${attention === 1 ? "session needs" : "sessions need"} attention` : ""}
        </div>
        <div id="list">{list}</div>
      </nav>
      <main id="main">
        <div id="top">
          <button
            className="icon"
            id="menu"
            title="Open sidebar"
            aria-label="Open sidebar"
            onClick={() => (matchMedia("(max-width:760px)").matches ? setSideOpen(true) : setSideHidden(false))}
          >
            <Icon d="M3 7a3 3 0 0 1 3-3h12a3 3 0 0 1 3 3v10a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3ZM9 4v16" />
          </button>
          <button className="icon" id="pen" title="New chat" aria-label="New chat" onClick={() => go(null)}>
            <Icon d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" />
          </button>
          <div id="title">{run ? (session?.title ?? run.slice(0, 8)) : "New chat"}</div>
          <div id="meta">
            {session
              ? [session.agent, session.model, ...formatMeterParts(meter ?? session.meter)]
                  .filter(Boolean)
                  .join(" · ")
              : ""}
          </div>
          {files.length > 0 && (
            <button
              id="chg"
              title="Files this turn changed"
              onClick={() => {
                setDiffOpen(true);
                if (run) void loadDiff(run);
              }}
            >
              {files.length} {files.length === 1 ? "file" : "files"} <span className="add mono">+{add}</span>
              <span className="del mono">−{del}</span>
            </button>
          )}
        </div>
        <aside id="diff" aria-label="Changes">
          <div className="head">
            <b>Changes</b>
            <span className="mono">
              <span className="add">+{add} </span>
              <span className="del">−{del}</span>
            </span>
            <button className="icon" title="Close" aria-label="Close changes" onClick={() => setDiffOpen(false)}>
              <Icon size={18} d="M6 6l12 12M18 6L6 18" />
            </button>
          </div>
          <div id="files">
            {files.length === 0 ? (
              <div className="none">
                {changes?.error ??
                  (changes?.snapshot_id
                    ? "No files changed."
                    : "No snapshot for this session: only turns started from this page record changes.")}
              </div>
            ) : (
              files.map((f) => <FileBlock key={f.path} f={f} open={files.length <= 12 && f.lines.length <= 400} />)
            )}
            {changes?.truncated && <div className="none">The diff is cut short: it is over 1 MB.</div>}
          </div>
        </aside>
        <div
          id="scroll"
          ref={scroller}
          onScroll={(e) => {
            const el = e.currentTarget;
            stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 120;
            setBelow(!stick.current);
          }}
        >
          <div id="thread">
            {turns.map((v, i) => (
              <TurnBlock key={v.key} view={v} now={now} end={i === turns.length - 1 && !running ? ending(session) : ""} />
            ))}
            {running && !turns.some((v) => v.turn.live && (v.turn.worked || v.turn.pending)) && (
              <div className="msg typing">
                <i />
                <i />
                <i />
              </div>
            )}
          </div>
        </div>
        {below && run && (
          <button
            id="down"
            title="Jump to latest"
            aria-label="Jump to latest"
            onClick={() => scroller.current?.scrollTo({ top: scroller.current.scrollHeight, behavior: "smooth" })}
          >
            <Icon size={18} d="M12 5v14M5 12l7 7 7-7" />
          </button>
        )}
        <div id="hello">
          <h1>What should Rio do?</h1>
          <p>{cwd ? "New chats run in " + cwd : ""}</p>
        </div>
        <div id="foot">
          <div id="box">
            <textarea
              id="text"
              ref={box}
              rows={1}
              placeholder={PLACEHOLDER[composer]}
              aria-label="Message"
              value={text}
              onChange={(e) => setText(e.target.value)}
              onKeyDown={onKey}
            />
            <div id="row">
              {composer === "new" && (
                <div id="opts">
                  <select aria-label="Agent" value={agent} onChange={(e) => setAgent(e.target.value)}>
                    {agents.map((a) => (
                      <option key={a}>{a}</option>
                    ))}
                  </select>
                  <input
                    placeholder="model (default)"
                    aria-label="Model"
                    autoComplete="off"
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                  />
                </div>
              )}
              <span id="mode">{composer === "steer" ? "Rio reads it at its next step" : ""}</span>
              {stops(running, ours) && (
                <button id="stop" title="Stop this run" onClick={stop}>
                  Stop
                </button>
              )}
              <button id="send" title="Send" aria-label="Send" disabled={!text.trim()} onClick={send}>
                <svg
                  width="18"
                  height="18"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.4"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M12 19V5M5 12l7-7 7 7" />
                </svg>
              </button>
            </div>
          </div>
          <div id="ideas">
            {IDEAS.map((idea) => (
              <button
                key={idea}
                onClick={() => {
                  setText(idea);
                  box.current?.focus();
                }}
              >
                {idea}
              </button>
            ))}
          </div>
          <div id="note" className={lost ? "lost" : ""}>
            {lost ? "Lost the connection to rio web. Open the link it printed to reconnect." : note}
          </div>
        </div>
      </main>
    </>
  );
}
