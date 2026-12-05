# Continue a session

Each run prints a session ID. Continue it with:

```sh
rio run --resume SESSION_ID "Also update the changelog."
```

The session lives in `~/.rio/sessions/SESSION_ID/`. `transcript.json` is the
model's context, `meta.json` holds the settings and meter, and `out/` holds full
command output. You can read or edit the transcript between runs.

Omit the task to continue an interrupted or failed run. A finished session needs
a task. Commands are not replayed; project files are not restored.
