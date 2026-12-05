# Architecture

Rio leaves the decisions to the model. It gives the model a short runtime
description, one `bash` tool, a transcript file it can edit, and a meter. The
design follows [Freehand](https://microsoft.github.io/FreeHand/).

## Packages

| Package | Job |
| --- | --- |
| `rio.ai` | Send one request to a model provider and return the final message. |
| `rio.agent` | The loop: call the model, run its commands, save the transcript. |
| `rio.coding` | Configure providers, models, credentials, and project instructions. |
| `rio.cli` | Parse commands, start or continue a session, and print items. |

## The loop

```mermaid
flowchart LR
    T[transcript.json] --> M[Model]
    M -->|bash calls| B[Run commands]
    B -->|output and meter| T
    M -->|reply, no call| D[Done]
```

Each turn:

1. Load `transcript.json`. If the model edited it, the edited version is sent.
2. Send the transcript as one cached user message, one text block per item.
3. Run each `bash` call in its own process group in the working directory.
4. Append the reply, each command with its output, and a meter line. Save.
5. A reply without a tool call ends the run. A reply cut off at the output token
   limit does not; the model gets another turn.

The model chooses each command's timeout (`timeout_s`, default 120 seconds, at
most one day) and can start long jobs detached with `nohup`. Output above 40,000
bytes shows its head and tail; the full output stays in `out/` in the session
directory.

## What the model sees

The system prompt describes the runtime in about 200 words. It has no rules about
how to approach the task. Project instructions (`AGENTS.md`) follow it.

The transcript is a JSON array of items:

| Item | Meaning |
| --- | --- |
| `{"user": ...}` | The task, or a message added on resume. |
| `{"assistant": ...}` | The model's text. |
| `{"bash": ..., "timeout_s": ..., "output": ...}` | One command and its result, ending in `[exit N, Ts]` or `[killed after Ns timeout]`. |
| `{"meter": ...}` | Turn number, context size, tokens, cost, and elapsed time. |
| `{"harness": ...}` | A note from the loop, such as a broken transcript edit. |

The model manages its own context: it can remove, shorten, or reorganize items
by writing the file. An edit that is not a JSON array of objects is ignored and
reported. Items added during the current turn follow the edited ones.

## Sessions

A session is a directory under `~/.rio/sessions/SESSION_ID/`:

| File | Content |
| --- | --- |
| `transcript.json` | The editable context. |
| `meta.json` | Working directory, provider, model, status, final reply, and meter. |
| `out/` | Full output of each command. |

Provider errors are retried with backoff inside `rio.ai`. An error that remains
stops the run with status `error`; resume continues it.

## Safety

Rio has no sandbox and no approval prompt. Commands run with your permissions.
Run Rio in a container or VM for code you do not trust.
