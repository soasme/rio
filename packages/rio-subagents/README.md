# rio-subagents

A [Rio](https://github.com/soasme/rio) extension that lets the model start subagents from codemode and keep working while they run.

## Install

```bash
uv tool install rio --with rio-subagents
```

Enable it in `~/.config/rio/config.json` with `{"extensions": ["rio_subagents"]}`, or per run with `rio run -e rio_subagents "..."`.

## `/mnt/subagents`

Shaped like Inferno `cmd(3)`, the same as Rio's `/cmd`:

| File | Read | Write |
| --- | --- | --- |
| `/mnt/subagents/` | `clone` and one `n/` per subagent | |
| `/mnt/subagents/clone` | reserves `n` | `ctl` lines for a new `n`; the reply is `n` (nothing is kept if they fail) |
| `n/ctl` | `n` | `agent NAME`, `model NAME`, `thinking LEVEL`, `verify CMD`, `run TASK`, `steer MESSAGE`, `kill` |
| `n/status` | `agents/n state agent model run_id seconds exit` (`Open`, `Running`, `Done`, `Killed`) | |
| `n/result` | the subagent's final reply, once it ends | |

`run` must come last: the rest of the message, newlines included, is the task. Settings come before `run` and cannot change after.

```python
jobs = {}
for name, task in [
    ("api", "Add pagination to GET /users; run pytest tests/api"),
    ("docs", "Document the pagination parameters in docs/api.md"),
]:
    with open("/mnt/subagents/clone", "r+") as f:
        f.write(f"model haiku\nthinking low\nrun {task}")
        jobs[name] = f.read().strip()
# ...keep working. Each ending arrives with a later result, or block on it:
print(
    open("/mnt/inbox").read()
)  # [system/steer/normal from subagents/0]: done, exit 0 after 84.2s: ...
print(open(f"/mnt/subagents/{jobs['api']}/result").read())
```

## Behaviour

- Each subagent is a full `rio run` in the same project, with its own run directory and the extensions from your config. Use its `run_id` from `status` to follow it (`rio session RUN`) or steer it yourself (`rio steer --run RUN "..."`).
- `steer MESSAGE` sends a message to a running subagent's inbox. `kill` stops it. Ending the parent session stops all of its subagents.
- At most 8 subagents run at once per session. Subagents may start subagents one level down (2 levels in all). Each subagent's parent and depth are recorded in `agents/RUN.json` next to Rio's runs directory.
- Subagents share the working tree, so give parallel subagents separate files.
