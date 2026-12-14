/** The rio-web server's API. */

const meta = document.querySelector<HTMLMetaElement>('meta[name="rio-token"]');
const TOKEN = meta ? meta.content : "";

export interface Meter {
  started_at: number;
  context_tokens: number | null;
  tokens: number;
  cost_usd: number | null;
  cost_estimated: boolean;
}

export interface Session {
  run_id: string;
  title: string;
  agent: string;
  model: string | null;
  cwd: string;
  started_at: string;
  returncode: number | null;
  state: "running" | "quiet" | "failed" | "done" | "stopped";
  attention: boolean;
  meter?: Meter | null;
}

export interface Sessions {
  sessions: Session[];
  cwd: string;
  agents: string[];
  default_agent?: string;
  default_model?: string | null;
}

export interface Changes {
  snapshot_id?: string;
  diff: string;
  truncated?: boolean;
  error?: string;
}

export async function api<T>(path: string, body?: unknown): Promise<T> {
  const init: RequestInit =
    body === undefined
      ? {}
      : { method: "POST", headers: { "Content-Type": "application/json", "X-Rio-Token": TOKEN }, body: JSON.stringify(body) };
  const r = await fetch(path, init);
  const data = await r.json().catch(() => ({ error: r.statusText }));
  if (!r.ok) throw new Error((data as { error?: string }).error || r.statusText);
  return data as T;
}
