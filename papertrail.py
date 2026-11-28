#!/usr/bin/env python3
"""Read-only research triage plus append-only sandbox results."""
import argparse
from collections import Counter
import math
import os
import stat
import hashlib
import json
import re
import signal
import sqlite3
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from xml.etree import ElementTree as ET

SOURCES = Path(__file__).resolve().parent / "fixtures"
TERMS = ("checkpoint", "recovery", "audit trail", "replay")
SAFE_ID = re.compile(r"[a-z0-9-]{1,50}\Z")

class Stopped(Exception):
    pass

def requested_stop(*_):
    raise Stopped

def read_feed(source: Path):
    with source.open("rb") as f:
        raw = f.read(65537)
    if len(raw) > 65536 or b"\0" in raw:
        raise ValueError("input exceeded its limits")
    if source.suffix == ".json":
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise ValueError("reading list needs an items array")
        items = payload["items"]
        field = lambda row, key: row.get(key, "") if isinstance(row, dict) else ""
    else:
        if b"<!" in raw:
            raise ValueError("feed markup rejected")
        root = ET.fromstring(raw)
        if root.tag != "rss":
            raise ValueError("expected RSS")
        items = root.findall("./channel/item")
        field = lambda row, key: row.findtext(key, "")
    if len(items) > 100:
        raise ValueError("too many items")
    valid, rejected, seen = [], 0, set()
    for entry in items:
        raw_fields = [field(entry, k) for k in ("guid", "title", "link", "description")]
        if not all(isinstance(v, str) for v in raw_fields):
            rejected += 1
            continue
        fields = [v.strip() for v in raw_fields]
        guid, title, url, evidence = fields
        if (not SAFE_ID.fullmatch(guid) or guid in seen or not title or not evidence
            or len(title) > 140 or len(evidence) > 1000 or url != f"https://example.org/{guid}"
            or any(ord(c)<32 for c in title+evidence)):
            rejected += 1
            continue
        seen.add(guid)
        text = f"{title} {evidence}".lower()
        hits = [term for term in TERMS if re.search(r"\b" + term + r"\b", text)]
        if len(hits) >= 2:
            valid.append((guid, title, url, evidence, hits))
    return sorted(valid, key=lambda x: (-len(x[4]), x[0])), rejected, hashlib.sha256(raw).hexdigest()

def tokens(text):
    return re.findall(r"[a-z]{3,}", text.lower())

def ranking_model(source):
    with source.open(encoding="utf-8") as stream:
        samples = json.load(stream)
    positives = Counter(w for row in samples["relevant"] for w in tokens(row))
    negatives = Counter(w for row in samples["irrelevant"] for w in tokens(row))
    size = len(positives.keys() | negatives.keys())
    totals = positives.total() + size, negatives.total() + size
    def score(text):
        return sum(math.log((1 + positives[w]) / totals[0]) -
                   math.log((1 + negatives[w]) / totals[1])
                   for w in sorted(set(tokens(text))) if w in positives or w in negatives)
    return score

def check_stop(path):
    if path.exists():
        raise Stopped

def validate_state(state):
    state.mkdir(mode=0o700, exist_ok=True)
    info = state.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("state must be a private local directory owned by the operator")
    for name in ("trace.jsonl", "papers.sqlite3", "papers.sqlite3-wal", "papers.sqlite3-shm", "papers.sqlite3-journal"):
        path = state / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("state file is not an owned plain file")

def run(source, state, delay=0, require_write=False, use_model=True):
    validate_state(state)
    run_id = uuid.uuid4().hex
    stop = state / "STOP"
    with (state / "trace.jsonl").open("a", encoding="utf-8") as log:
        def emit(event, **payload):
            record = dict(at=datetime.now(UTC).isoformat(), run=run_id, event=event, **payload)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            log.write(line + "\n")
            log.flush()
            print(line, flush=True)

        emit("trigger", source=source.name, scope="local sandbox research input", cost_usd=0)
        try:
            check_stop(stop)
            entries, rejected, sha = read_feed(source)
            emit("read", sha256=sha, candidates=len(entries), rejected=rejected, cost_usd=0)
            # Capability boundary: input never chooses a tool or destination.
            if require_write:
                emit("blocked", policy="only sandbox SQLite results; external write denied")
                return 3
            check_stop(stop)
            if use_model and entries:
                score = ranking_model(SOURCES / "training.json")
                ranking = {e[0]: round(score(f"{e[1]} {e[3]}"), 6) for e in entries}
                entries.sort(key=lambda e: (-ranking[e[0]], e[0]))
                emit("model", name="local multinomial Naive Bayes", ranked=[e[0] for e in entries], scores=ranking)
            db = sqlite3.connect(state / "papers.sqlite3", timeout=0.1)
            try:
                db.execute("CREATE TABLE IF NOT EXISTS papers (id TEXT PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL, evidence TEXT NOT NULL)")
                db.execute("CREATE TABLE IF NOT EXISTS digests (hash TEXT PRIMARY KEY, body TEXT NOT NULL)")
                check_stop(stop)
                if not entries:
                    emit("complete", new_papers=0, new_digest=False)
                    return 0
                body = "\n".join(f"{title}\n  Evidence: {evidence}\n  Source: {url}\n  Signals: {', '.join(hits)}"
                                 for _, title, url, evidence, hits in entries)
                digest = hashlib.sha256(body.encode()).hexdigest()
                emit("queued", why="matches reliability signals; commit only if not stopped",
                     ids=[e[0] for e in entries], digest=digest, cost_usd=0)
                deadline = time.monotonic() + delay
                while time.monotonic() < deadline:
                    check_stop(stop)
                    time.sleep(min(0.025, max(0, deadline-time.monotonic())))
                check_stop(stop)
                db.execute("BEGIN IMMEDIATE")
                check_stop(stop)
                new = 0
                for guid, title, url, evidence, _ in entries:
                    check_stop(stop)
                    new += db.execute("INSERT OR IGNORE INTO papers VALUES (?,?,?,?)",
                                      (guid,title,url,evidence)).rowcount
                added = db.execute("INSERT OR IGNORE INTO digests VALUES (?,?)", (digest,body)).rowcount
                check_stop(stop)
                # The final check precedes the one local transaction boundary.
                # A stop cannot undo an already committed SQLite transaction.
                mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
                try:
                    if signal.sigpending() & {signal.SIGINT, signal.SIGTERM}:
                        raise Stopped
                    check_stop(stop)
                    db.commit()
                    emit("complete", new_papers=new,new_digest=bool(added),body=body,cost_usd=0)
                finally:
                    signal.signal(signal.SIGINT, signal.SIG_IGN)
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                return 0
            finally:
                db.close()
        except Stopped:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            emit("stopped", status="no uncommitted result retained")
            return 2
        except (OSError, ValueError, ET.ParseError, sqlite3.Error) as exc:
            emit("failed", reason=type(exc).__name__)
            return 1

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state", default="./run-data")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--fixture", choices=("feed.xml","malformed.xml"), default="feed.xml")
    group.add_argument("--reading-list", type=Path, help="operator-selected local JSON file")
    ap.add_argument("--hold", type=float, default=0.0, help="local operator delay to observe a queued write")
    ap.add_argument("--test-external-write", action="store_true", help="exercise the policy rejection; no such tool exists")
    ap.add_argument("--baseline", action="store_true", help="use keyword ordering without local ranker")
    args = ap.parse_args()
    if not 0 <= args.hold <= 30:
        ap.error("hold must be in [0, 30]")
    signal.signal(signal.SIGTERM, requested_stop)
    signal.signal(signal.SIGINT, requested_stop)
    try:
        if args.reading_list and (args.reading_list.suffix != ".json" or not args.reading_list.is_file()
                                  or args.reading_list.is_symlink()):
            ap.error("reading list must be a plain local JSON file")
        return run(args.reading_list or SOURCES / args.fixture, Path(args.state), args.hold,
                   args.test_external_write, not args.baseline)
    except (ValueError, OSError):
        print("Invalid or inaccessible local state directory", file=sys.stderr)
        return 1

if __name__ == "__main__":
    sys.exit(main())
