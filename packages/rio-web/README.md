# rio-web

A [Rio](https://github.com/soasme/rio) extension: chat with Rio in a local web page. Start runs, watch them stream, reply, steer, and stop, from a laptop or a phone. One Python file serves one prebuilt HTML page, so installing needs no Node and no build step.

## Install

```bash
uv tool install rio --with rio-web
```

Enable it with `rio ext enable rio_web`, then, in the project to work on:

```bash
rio ext run web            # or: rio ext run --cwd /path/to/repo --mcp-config mcp.json -a codex -m gpt-5.4 -t high web 9000
# Rio: http://127.0.0.1:8765/?t=...
```

`rio ext run` options (`--cwd`, `--mcp-config`, `-e`/`--extension`, `-a`/`--agent`, `-m`/`--model`, `-t`/`--thinking`, `--verify`, and extension flags) are forwarded to turns started from the page, and `-a`/`-m` prefill the composer defaults.

## The page

- **Sidebar:** sessions from this directory, newest first. The groups are **Needs attention** (running but no event for 10 minutes), **Failed**, **Running**, then by age. A run stopped with Ctrl-C or **Stop** is marked stopped, not failed. The tab title counts those that need attention.
- **Answer first:** you say what you want done; Rio works it through. Each turn shows the answer, with one line above it for the work: "Working · 39s · Reading src/slug.py" while the agent runs, "Worked for 1m 47s · 4 steps" once it ends. Click the line for the narration, thinking, and each tool call with its code and output. The chat streams over server-sent events.
- **Composer:** what a message does depends on the session's state.

  | Session | Message |
  | --- | --- |
  | New chat | starts `rio run` in the directory `rio ext run web` started in, with the agent and model picked below the box |
  | Finished | resumes it (`rio run --resume`): the agent continues the same conversation |
  | Running | steers it (`rio steer`) |

  **Stop** cancels a run this page started. Enter sends; Shift+Enter adds a line.
- **Changes:** each turn this page starts takes a workspace snapshot (`rio run --snapshot`), so the header shows how many files the latest turn changed. Click it for the diff, per file, live while the turn runs. `rio snapshot restore` undoes a turn.

The page logs each message it sends in the run directory (`web.jsonl`), because agent CLIs do not echo the user's message. A session started elsewhere shows its task as the first message.

## Access

- The server listens on `127.0.0.1` only. Each launch makes a new token; the printed link sets it as an `HttpOnly`, `SameSite=Strict` cookie and drops it from the URL.
- Every request needs the cookie and the loopback `Host` header (no DNS rebinding). Every send or stop also needs the token in an `X-Rio-Token` header and this page's `Origin`, so another site cannot act through your browser.
- The page's script and style run only with a fresh per-response nonce (`Content-Security-Policy: default-src 'none'; script-src 'nonce-…'`). Agent output is always rendered as React text nodes, never as HTML. Framing is denied and nothing is cached.
- These rules live in `rio_web.policy`. Tanny checks their contracts, and `specs/web.py` checks them against a foreign site, DNS rebinding, and two tabs sending to one session at once: at most one turn runs, and no message goes to an agent that is not reading yet.
- To use it from a phone, reach the loopback port through something you already trust, such as `ssh -L 8765:127.0.0.1:8765 host` or a private network that forwards to `127.0.0.1`. Anyone with the link can run agents in that directory.

## The page

The page is a React app in TypeScript, under `ui/`, managed with pnpm. `pnpm build` compiles it with esbuild into `src/rio_web/app.html`: one file, with the script inlined under the server's nonce. That file is committed, so the wheel ships it and installing needs no Node.

```
cd packages/rio-web/ui
pnpm install
pnpm build    # rewrite src/rio_web/app.html
pnpm check    # types, unit tests, and that app.html matches the sources
```

`ui/src/turn.ts` is a [Temporal Typing](https://github.com/soasme/temporal-typing) specification that the page also runs. Each turn's items go through its `Turn`: text that a step follows folds into the work line as narration, the last text is the answer, and Copy appears only once the turn ends. Its `mode` and `stops` contracts decide what the composer does and when Stop shows. `tanny check packages/rio-web/ui/src/turn.ts` checks all three.
