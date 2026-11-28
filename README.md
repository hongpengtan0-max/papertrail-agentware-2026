# PaperTrail
A small research agent that ranks a fictional RSS feed, writes a real local SQLite library and creates a source-linked digest. It is an isolated research workflow, not a public web crawler. No API key, model download, package install, or network access is required to run it.

## Run in a fresh directory
Prerequisites: Linux or macOS with Python 3.11+ and standard-library SQLite. Run from the repository root:
```sh
state="$(mktemp -d)"
python3 papertrail.py --state "$state"
python3 papertrail.py --state "$state"    # replay: adds zero rows
python3 -m unittest discover -s tests -v
cat "$state/trace.jsonl"                 # timestamped, replayable audit
```

Compare the runtime ranker with keyword-only ordering: add `--baseline`. The fictional feed has three rows: two accepted and written, one irrelevant excluded. The local model orders `paper-a` before `paper-c`; keyword-only orders them in reverse. To inspect the database from a fresh process:
```sh
python3 - "$state" <<'PY'
import sqlite3, sys
from pathlib import Path
with sqlite3.connect((Path(sys.argv[1]) / 'papers.sqlite3').as_uri()+'?mode=ro', uri=True) as db:
    print(db.execute('SELECT id FROM papers ORDER BY id').fetchall())
    print(db.execute('SELECT COUNT(*) FROM digests').fetchone())
PY
```

## Observe and stop
Run again with a **different empty state directory** and `--hold 10`. This operator-controlled test delay is off by default and does not simulate a remote action. When the JSON stream reports `queued`, press Ctrl-C, send SIGTERM, or create the empty `STOP` file inside that state directory from a separate terminal. Exit 2 and the `stopped` event mean the pending write did not reach commit; the tests verify zero rows from a separate SQLite connection. Completed commits are not undone. Only remove STOP in a private demo directory when intentionally starting another run.

`--fixture malformed.xml` fails safely. `--test-external-write` exercises the denied capability; it makes no external call.
See [AGENT.md](AGENT.md), [SAFETY.md](SAFETY.md), and [test status](tests/RESULTS.md).

Local JSON (operator-selected file) is also accepted with `--reading-list path.json` in place of the bundled RSS. Its top level is `{"items": [...]}`; every row uses the fields `guid`, `title`, `link`, and `description`. As with RSS, only fictional `example.org` citations scoped to their row ID are accepted; no URL is opened.
