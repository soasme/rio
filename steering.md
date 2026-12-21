# Steering & Event Inbox

Rio routes human steering, ACP editor steering, and live external MCP server notifications through one ordered, session-scoped inbox. The agent sees new messages at the end of its next `python` result, or by reading `/mnt/inbox`.

## Sources

| Source | How events arrive |
| --- | --- |
| Human CLI | `rio steer "Focus on parser tests"` (targets the active run for `cwd`) or `rio steer <session id> "Focus on parser tests"` |
| ACP editor | `_rio/steer` JSON-RPC request or notification over `rio acp` |
| External MCP server | Live stdio or Streamable HTTP SSE notifications (`notifications/message`, `notifications/resources/updated`, `notifications/tools/list_changed`, `notifications/progress`, `notifications/rio/steer`) |
| Extensions | `ctx.steer(body, sender=..., priority=...)` inside any extension handler |
| `/cmd` jobs | `notify` in `/cmd/n/ctl`: output lines and a final `end` event as `system/notify` from `cmd/n` ([OAFS](oafs.md)) |

## Delivery

New messages are appended once to the next `python` result, above the status line, and marked delivered. `/mnt/inbox` works like a Plan 9 plumber port: a read returns new messages, one `[sender] body` line each, and blocks until one arrives (bounded by the call's `timeout_s`).

```python
print(open("/mnt/inbox").read())
```

The appended block starts with `[rio inbox KEY: N new event(s)]`. `KEY` is 8 random hex digits made for each run, named in the system prompt, and handed to `rio mcp` in `RIO_INBOX_KEY`, which it removes from its environment, so neither `/env` nor `/cmd` sees it. A file or command output can print a line that looks like the inbox, but it cannot know the key, so the model can tell a real steer from a forged one. In tests with Claude Haiku, the model followed a real steer mid-run and ignored a forged one in a file. A process that can run code as you can still write to the inbox itself; the key stops forged text, not other programs.

This delivery state machine is model-checked in `specs/inbox_events.py` and proved in `tests/lean/RioAgent.lean`.

## Storage (Maildir)

Each run stores events in a [Maildir](https://cr.yp.to/proto/maildir.html) at `~/.local/state/rio/runs/<run_id>/inbox/` (dirs `0700`, files `0600`, symlinks refused) and publishes active discovery metadata in `0600` `run.json` (removed cleanly on shutdown).

| State | File |
| --- | --- |
| `unread` | `new/<time>.<id>.<host>` |
| `delivered` | `cur/<time>.<id>.<host>:2,` |

Writers create `tmp/<name>` and rename it into `new/`. The event id is the 12-hex unique part of the name. State lives on disk, so a new `rio mcp` on the same run dir (such as each ACP turn) does not re-deliver events.

## Wire Format (v1)

Each message file holds one JSON object:

```json
{
  "v": 1,
  "ts": "2026-12-09T10:00:00+00:00",
  "source": "human",
  "kind": "steer",
  "sender": "human",
  "priority": "high",
  "body": "Stop editing auth.py; focus on parser.py tests.",
  "data": {}
}
```

- **Allowed enums**: `source` in `{"human", "agent", "mcp", "system"}`; `kind` in `{"steer", "notify", "mcp_notification"}`; `priority` in `{"normal", "high", "interrupt"}`.
- **Bounds**: `run_id` matches `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, `body` is capped at 16,384 characters, the whole message at 128 KiB (larger messages are rejected), and runs whose `run.lock` is not held by a live process are ignored.
