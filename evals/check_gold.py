#!/usr/bin/env python3
"""Run every gold_sql in questions.json against the built fixtures.

    python evals/check_gold.py [--fixtures DIR] [--show]

Prints the row count per question. Exits non-zero if any gold query errors, if
any returns 0 rows without 'expected-empty' in its notes, or if an
'expected-empty' question returns rows. Run build_fixtures.py first.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
CATEGORIES = {"timestamp", "literal", "enum", "join", "aggregate", "latest", "negative"}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fixtures", default=str(HERE / "fixtures"))
    ap.add_argument("--questions", default=str(HERE / "questions.json"))
    ap.add_argument("--show", action="store_true", help="print the first rows of each answer")
    args = ap.parse_args()

    questions = json.loads(Path(args.questions).read_text(encoding="utf-8"))
    fixtures = Path(args.fixtures)
    failures, ids = [], Counter(q["id"] for q in questions)
    for dup in [i for i, n in ids.items() if n > 1]:
        failures.append(f"{dup}: duplicate id")
    expected_empty = 0
    for q in questions:
        qid = q["id"]
        if q.get("category") not in CATEGORIES:
            failures.append(f"{qid}: unknown category {q.get('category')!r}")
        db = fixtures / q["db"]
        if not db.exists():
            failures.append(f"{qid}: missing fixture {db} (run build_fixtures.py)")
            continue
        empty_ok = "expected-empty" in q.get("notes", "")
        expected_empty += empty_ok
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            rows = con.execute(q["gold_sql"]).fetchall()
        except sqlite3.Error as e:
            failures.append(f"{qid}: SQL error: {e}")
            print(f"{qid:10s} ERROR  {e}")
            continue
        finally:
            con.close()
        status = "ok"
        if not rows and not empty_ok:
            status = "EMPTY"
            failures.append(f"{qid}: returned 0 rows")
        elif rows and empty_ok:
            status = "NOT-EMPTY"
            failures.append(f"{qid}: expected-empty but returned {len(rows)} rows")
        elif len(rows) > 50:
            status = "TOO-BIG"
            failures.append(f"{qid}: {len(rows)} rows (> 50)")
        print(f"{qid:10s} {q['category']:9s} {len(rows):3d} rows  {status}")
        if args.show:
            for r in rows[:6]:
                print("             ", r)
    if expected_empty > 2:
        failures.append(f"{expected_empty} expected-empty questions (max 2)")
    print(f"\n{len(questions)} questions, categories: {dict(Counter(q['category'] for q in questions))}")
    if failures:
        print("\nFAILURES:\n  " + "\n  ".join(failures))
        return 1
    print("all gold queries OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
