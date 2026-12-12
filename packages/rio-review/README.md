# rio-review

A [Rio](https://github.com/soasme/rio) extension that records each run's calls and points out the work the run wasted.

```bash
uv tool install rio --with rio-review
# ~/.config/rio/config.json: {"extensions": ["rio_review"]}
rio ext run review          # the latest run in this directory
rio ext run review RUN_ID
```

```text
Run 7f3a91c2: 14 python calls (4 failed, 63.2s), 3 commands; slowest: call 9, 41.0s
- Calls 3, 6 and 8 ran the same code for the same result: print(open("src/app.py").read())
- Read src/app.py 3 times while nothing changed it (calls 3, 6 and 8)
- 3 errors in a row (calls 10 to 12)
- `pytest -q` failed 3 times
```

## What it records

While the extension is on, each `python` call and each finished `/cmd` job adds one line to `calls.jsonl` in the run directory (`0600`):

| Kind | Fields |
| --- | --- |
| `python` | call number, code (first 4000 characters), whether it failed, seconds, a digest of the result |
| `cmd` | command, status, exit code |

The result itself is not stored, only a digest of it with the status line's seconds and the long-output path left out, so two calls that got the same result have the same digest. Agent CLIs keep their own transcripts, and Rio writes `events.jsonl` only for `--format json`; `calls.jsonl` is there for every run.

## What it names

| Finding | When |
| --- | --- |
| Same code, same result | A call repeats an earlier one's code and gets the same result |
| Rereads | A file is read 3 or more times with no write to it in between (literal `open("path")` only) |
| Errors in a row | 3 or more failed calls in a row |
| A failing command | One `/cmd` command fails 3 or more times |

Re-reading a file after changing it, or re-running a command that then passes, is not counted. The counters are `rio_review.rules`, whose contracts Tanny checks; `RioAgent.lean` proves that a write resets the read count and that the count never exceeds the calls.
