# Steering & Event Inbox

Rio routes human steering, peer-agent messages, ACP editor steering, and live external MCP server notifications through one ordered, session-scoped event inbox mounted at `/mnt/inbox/`.

## Sources

| Source | How events arrive |
| --- | --- |
| Human CLI | `rio steer "Focus on parser tests"` (targets the active run for `cwd`, or `--run <id>`) |
| ACP editor | `rio/steer` or `session/steer` JSON-RPC request/notification over `rio acp` |
| Peer agent | Writing a dict payload to `/mnt/inbox` from another active Rio run |
| External MCP server | Live stdio or Streamable HTTP SSE notifications (`notifications/message`, `notifications/resources/updated`, `notifications/tools/list_changed`, `notifications/progress`, `notifications/rio/steer`) |
| Extensions | `ctx.steer(body, sender=..., priority=...)` inside any extension handler |

## Reading & Sending via `/mnt/inbox/`

```python
# Check unread events or wait for the next event
print(open("/mnt/inbox/unread").read())
print(open("/mnt/inbox/wait").read())

# Custom wait timeout in seconds (1..300)
with open("/mnt/inbox/wait", "r+") as f:
    f.write("10")
    arrived = f.read()

# Inspect and acknowledge an event
print(open("/mnt/inbox/3f9c2a7b1d04").read())
with open("/mnt/inbox/3f9c2a7b1d04/ack", "w") as f:
    f.write("ok")

# Discover sibling Rio runs and send peer steering
print(open("/mnt/inbox/peers").read())
with open("/mnt/inbox", "w") as f:
    f.write(repr({"to": "20261209-120000-abc123", "body": "API schema changed; rebase."}))

# Subscribe to live MCP notifications
with open("/mnt/inbox/subscribe", "w") as f:
    f.write(repr({"server": "ci", "uri": "ci://builds/latest"}))
```

## Exactly-Once Piggybacking

Undelivered (`unread`) events are piggybacked once onto the end of the next `python` tool response above `[exit N, Ts]` and transition from `unread` to `delivered`. They remain visible under `/mnt/inbox/unread` until explicitly acknowledged (`acked`) via `/mnt/inbox/<id>/ack` or `/mnt/inbox/ack`.

This delivery state machine is model-checked in `specs/inbox_events.py` and proved in `tests/lean/RioAgent.lean`.

## Storage (Maildir)

Each run stores events in a [Maildir](https://cr.yp.to/proto/maildir.html) at `~/.rio/runs/<run_id>/inbox/` (dirs `0700`, files `0600`, symlinks refused) and publishes active discovery metadata in `0600` `run.json` (removed cleanly on shutdown).

| State | File |
| --- | --- |
| `unread` | `new/<time>.<id>.<host>` |
| `delivered` | `cur/<time>.<id>.<host>:2,` |
| `acked` | `cur/<time>.<id>.<host>:2,S` |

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
- **Bounds**: `run_id` matches `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`, `body` is capped at 16,384 characters, the whole message at 128 KiB (larger messages are rejected), and stale `run.json` entries from dead PIDs are ignored.
- **Cross-workspace isolation**: peer steering defaults to runs sharing the same `cwd` unless `"inbox": {"cross_workspace_peers": true}` is set in `~/.rio/config.json`.
