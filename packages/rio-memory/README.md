# rio-memory

A [Rio](https://github.com/soasme/rio) extension that gives each project notes and a list of earlier sessions that carry across runs, so the model does not relearn the build or repeat the same searches.

## Install

```bash
uv tool install rio --with rio-memory
```

Enable it in `~/.config/rio/config.json` with `{"extensions": ["rio_memory"]}`, or per run with `rio run -e rio_memory "..."`.

## `/mnt/memory`

The project is the git root that contains the working directory (or the directory itself outside git).

| File | Read | Write |
| --- | --- | --- |
| `/mnt/memory/` | `index`, `sessions`, and each `NAME.md` | |
| `index` | one line per note: `NAME.md: first line` | |
| `sessions` | earlier runs in this project, newest first: `time run status exit: task -> reply` (20 shown) | |
| `NAME.md` | the note | replaces the note; an empty write deletes it |

```python
print(open("/mnt/memory/sessions").read())
with open("/mnt/memory/build.md", "w") as f:
    f.write("How to build and test\n\nuv sync; make check (needs lake for tests/lean)\n")
```

Before each run the plugin appends a short "Project memory" section to the system prompt: what `/mnt/memory` is, how many earlier sessions there are, and the note index.

## Limits

- Note names are `a-z`, `0-9` and `-`, ending in `.md` (at most 64 characters). A note holds up to 16 KiB; a project holds up to 100 notes.
- Notes live outside the repository, in `memory/<hash of the project path>/` next to Rio's runs directory, and are private to your user. Only the model running for you writes them, but anything it read can end up in a note, so treat notes like the rest of the model's output.
- Session listing reads Rio's run records (`rio session --list`); nothing extra is stored.
