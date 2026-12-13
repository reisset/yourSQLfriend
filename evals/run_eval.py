"""Run the forensic accuracy eval through the real app pipeline.

Each question gets a fresh session: upload the fixture DB, stream the chat
answer from the live LLM, extract the SQL exactly as the frontend does, save
the answer, then call /execute_sql (so the auto-correction loop is part of
what is measured). The result rows are compared with the gold query's rows.

    python evals/build_fixtures.py            # once
    python evals/run_eval.py --label baseline --reasoning fast
    python evals/run_eval.py --compare evals/results/baseline-fast.json evals/results/new-fast.json

Needs a provider running (LM Studio on :1234 by default). Point PYTHONPATH at
another checkout's src/ to measure a different version of the app.
"""

import argparse
import collections
import itertools
import json
import os
import re
import sqlite3
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# Isolate the app's data dir (sessions, uploads, logs) BEFORE importing it —
# the eval must never touch the user's real ~/.yourSQLfriend.
_DATA_ROOT = tempfile.mkdtemp(prefix='ysf-eval-')
os.environ['APPDATA'] = _DATA_ROOT
os.environ['HOME'] = _DATA_ROOT

from yoursqlfriend import app as app_module  # noqa: E402
from yoursqlfriend import __version__  # noqa: E402

# Same extraction as static/js/sql.js extractSql()
TAGGED_SQL_RE = re.compile(r'```(?:sqlite|sql)[ \t]*\r?\n?([\s\S]*?)```', re.IGNORECASE)
ANY_FENCE_RE = re.compile(r'```[^\n`]*\r?\n([\s\S]*?)```')
SQL_START_RE = re.compile(r'^(SELECT|WITH|EXPLAIN|PRAGMA)\b', re.IGNORECASE)
THINK_RE = re.compile(r'<think>[\s\S]*?</think>', re.IGNORECASE)


def extract_sql(text):
    text = THINK_RE.sub('', text)
    m = TAGGED_SQL_RE.search(text)
    if m:
        return m.group(1).strip() or None
    m = ANY_FENCE_RE.search(text)
    candidate = (m.group(1) if m else text).strip()
    return candidate if SQL_START_RE.match(candidate) else None


# ---------- result comparison ----------

_DT_RE = re.compile(r'^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?)(?:\.\d+)?(?:Z|\+00:00| UTC)?)?$')


def norm(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float):
        if v.is_integer():
            return int(v)
        return round(v, 2)
    if isinstance(v, str):
        s = v.strip()
        m = _DT_RE.match(s)
        if m:
            # Questions ask for dates; a full timestamp on the right day is
            # the same answer (gold queries return date() values).
            return m.group(1)
        # numbers that came back as text (big-int JSON safety, CAST AS TEXT)
        if re.fullmatch(r'-?\d+', s):
            return int(s)
        return s
    return v


def results_match(gold_rows, pred_rows, order_matters):
    """Gold columns must appear (by value) among the predicted columns;
    extra predicted columns are allowed. Row count must match exactly."""
    if not gold_rows or not pred_rows:
        return not gold_rows and not pred_rows
    if len(gold_rows) != len(pred_rows):
        # "Which pages were visited" answered with a repeated URL is the same
        # answer: fall back to comparing distinct rows (list questions only).
        if order_matters:
            return False
        return _match(sorted(set(gold_rows), key=repr), sorted(set(pred_rows), key=repr), False)
    return _match(gold_rows, pred_rows, order_matters)


def _match(gold_rows, pred_rows, order_matters):
    if len(gold_rows) != len(pred_rows):
        return False
    g = [tuple(norm(v) for v in r) for r in gold_rows]
    p = [tuple(norm(v) for v in r) for r in pred_rows]
    k, m = len(g[0]), len(p[0]) if p else 0
    if k == 1 and len(g) == 1:  # scalar answer: any cell of the single row
        return any(c == g[0][0] for c in p[0])

    def colbag(rows, i):
        return collections.Counter(r[i] for r in rows)

    cands = []
    for j in range(k):
        gb = colbag(g, j)
        cj = [i for i in range(m) if colbag(p, i) == gb]
        if not cj:
            return False
        cands.append(cj)
    for combo in itertools.islice(itertools.product(*cands), 2000):
        if len(set(combo)) != len(combo):
            continue
        proj = [tuple(r[i] for i in combo) for r in p]
        if order_matters:
            if proj == g:
                return True
        elif collections.Counter(proj) == collections.Counter(g):
            return True
    return False


def _gold(q, db_path):
    """Gold row sets: the main answer plus any equally valid alternatives
    (gold_sql_alt — e.g. contacts named by display name or by username)."""
    sqls = [q['gold_sql']] + list(q.get('gold_sql_alt', []))
    with sqlite3.connect(f'file:{db_path}?mode=ro', uri=True) as conn:
        return [conn.execute(sql).fetchall() for sql in sqls]


# ---------- one question ----------

def read_sse(resp):
    answer, thinking, usage, error = [], 0, None, None
    event = None
    for raw in resp.response:
        for line in raw.decode('utf-8', 'replace').splitlines():
            if line.startswith('event: '):
                event = line[7:].strip()
            elif line.startswith('data: '):
                data = json.loads(line[6:])
                if event == 'token':
                    answer.append(data['chunk'])
                elif event == 'thinking':
                    thinking += 1
                elif event == 'done':
                    usage = data.get('token_usage')
                elif event == 'error':
                    error = data.get('message')
    return ''.join(answer), thinking, usage, error


def run_question(q, fixtures_dir, reasoning, provider):
    rec = {'id': q['id'], 'category': q['category'], 'question': q['question']}
    db_path = os.path.join(fixtures_dir, q['db'])
    gold_rows = _gold(q, db_path)[0]

    client = app_module.app.test_client()
    with open(db_path, 'rb') as f:
        up = client.post('/upload', data={'database_file': (f, q['db'])},
                         content_type='multipart/form-data')
    if up.status_code != 200:
        rec.update(ok=False, stage='upload', error=up.get_json())
        return rec

    t0 = time.monotonic()
    resp = client.post('/chat_stream', json={'message': q['question'], 'provider': provider,
                                             'reasoning': reasoning})
    if resp.status_code != 200:
        rec.update(ok=False, stage='chat', error=resp.get_data(as_text=True)[:300])
        return rec
    answer, thinking_chunks, usage, error = read_sse(resp)
    rec['chat_s'] = round(time.monotonic() - t0, 1)
    rec['prompt_tokens'] = (usage or {}).get('prompt_tokens')
    rec['thinking_chunks'] = thinking_chunks
    rec['answer'] = answer[-1500:]
    if error:
        rec.update(ok=False, stage='chat', error=error)
        return rec
    client.post('/save_assistant_message', json={'content': answer, 'token_usage': usage})

    sql = extract_sql(answer)
    rec['sql'] = sql
    if not sql:
        rec.update(ok=False, stage='no_sql')
        return rec

    t1 = time.monotonic()
    ex = client.post('/execute_sql', json={'sql_query': sql})
    rec['exec_s'] = round(time.monotonic() - t1, 1)
    body = ex.get_json() or {}
    if ex.status_code != 200:
        rec.update(ok=False, stage='execute', error=body.get('error'))
        return rec
    if body.get('retried'):
        rec['corrected_sql'] = body.get('corrected_sql')
        rec['correction_rounds'] = body.get('correction_rounds')
    rows = body.get('query_results') or []
    pred = [tuple(r.values()) for r in rows]
    rec['rows'] = len(pred)
    rec['gold_rows'] = len(gold_rows)
    rec['ok'] = any(results_match(g, pred, q.get('order_matters', False)) for g in _gold(q, db_path))
    rec['stage'] = 'match' if rec['ok'] else 'wrong_result'
    if not rec['ok']:
        rec['pred_sample'] = [list(map(str, r))[:6] for r in pred[:3]]
        rec['gold_sample'] = [list(map(str, r)) for r in gold_rows[:3]]
    return rec


def summarize(results):
    by_cat = collections.defaultdict(lambda: [0, 0])
    for r in results:
        by_cat[r['category']][1] += 1
        by_cat[r['category']][0] += bool(r.get('ok'))
    total_ok = sum(bool(r.get('ok')) for r in results)
    lines = [f"TOTAL {total_ok}/{len(results)} ({100 * total_ok / max(len(results), 1):.0f}%)"]
    for cat, (ok, n) in sorted(by_cat.items()):
        lines.append(f"  {cat:<10} {ok}/{n}")
    stages = collections.Counter(r.get('stage') for r in results if not r.get('ok'))
    if stages:
        lines.append("  failures: " + ', '.join(f"{k}={v}" for k, v in stages.most_common()))
    chat = [r['chat_s'] for r in results if r.get('chat_s') is not None]
    if chat:
        lines.append(f"  chat time: median {sorted(chat)[len(chat) // 2]}s, total {sum(chat):.0f}s")
    pt = [r['prompt_tokens'] for r in results if r.get('prompt_tokens')]
    if pt:
        lines.append(f"  prompt tokens: median {sorted(pt)[len(pt) // 2]}, max {max(pt)}")
    return '\n'.join(lines)


def compare(path_a, path_b):
    a = {r['id']: r for r in json.load(open(path_a, encoding='utf-8'))['results']}
    b = {r['id']: r for r in json.load(open(path_b, encoding='utf-8'))['results']}
    print(f"A = {path_a}\nB = {path_b}\n")
    print("A:\n" + summarize(list(a.values())))
    print("B:\n" + summarize(list(b.values())))
    print("\nChanged:")
    for qid in sorted(set(a) & set(b)):
        if bool(a[qid].get('ok')) != bool(b[qid].get('ok')):
            arrow = 'FIXED ' if b[qid].get('ok') else 'BROKE '
            print(f"  {arrow} {qid} [{a[qid]['category']}] {a[qid].get('stage')} -> {b[qid].get('stage')}")


def rescore(path, questions_path, fixtures_dir):
    """Score a results file again (after a scorer fix) by re-running each
    question's final SQL read-only — the model is not called."""
    data = json.load(open(path, encoding='utf-8'))
    qs = {q['id']: q for q in json.load(open(questions_path, encoding='utf-8'))}
    for rec in data['results']:
        final = rec.get('corrected_sql') or rec.get('sql')
        if rec.get('stage') not in ('match', 'wrong_result') or not final:
            continue
        q = qs[rec['id']]
        db = os.path.join(fixtures_dir, q['db'])
        with sqlite3.connect(f'file:{db}?mode=ro', uri=True) as conn:
            pred = conn.execute(final).fetchall()
        rec['ok'] = any(results_match(g, pred, q.get('order_matters', False)) for g in _gold(q, db))
        rec['stage'] = 'match' if rec['ok'] else 'wrong_result'
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=1, default=str)
    print(summarize(data['results']))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--questions', default=os.path.join(HERE, 'questions.json'))
    ap.add_argument('--fixtures', default=os.path.join(HERE, 'fixtures'))
    ap.add_argument('--reasoning', default='fast', choices=['fast', 'thorough'])
    ap.add_argument('--provider', default='lmstudio')
    ap.add_argument('--label', default='run')
    ap.add_argument('--ids', help='comma-separated question ids or prefixes')
    ap.add_argument('--out', help='results JSON path (default evals/results/<label>-<reasoning>.json)')
    ap.add_argument('--compare', nargs=2, metavar=('A', 'B'))
    ap.add_argument('--rescore', metavar='RESULTS',
                    help='re-check a results file with the current scorer (re-runs its final SQL, no LLM)')
    args = ap.parse_args()

    if args.compare:
        compare(*args.compare)
        return
    if args.rescore:
        rescore(args.rescore, args.questions, args.fixtures)
        return

    questions = json.load(open(args.questions, encoding='utf-8'))
    if args.ids:
        wanted = args.ids.split(',')
        questions = [q for q in questions if any(q['id'].startswith(w) for w in wanted)]

    out = args.out or os.path.join(HERE, 'results', f"{args.label}-{args.reasoning}.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    results = []
    print(f"yourSQLfriend {__version__} from {os.path.dirname(app_module.__file__)}")
    for i, q in enumerate(questions, 1):
        try:
            rec = run_question(q, args.fixtures, args.reasoning, args.provider)
        except Exception as e:  # keep going — one broken question must not sink the run
            rec = {'id': q['id'], 'category': q['category'], 'ok': False, 'stage': 'harness',
                   'error': repr(e)}
        results.append(rec)
        mark = 'PASS' if rec.get('ok') else 'FAIL'
        extra = '' if rec.get('ok') else f" ({rec.get('stage')})"
        fix = ' [corrected]' if rec.get('corrected_sql') else ''
        print(f"[{i:2}/{len(questions)}] {mark} {q['id']:<12} {rec.get('chat_s', '-')}s{fix}{extra}",
              flush=True)
        with open(out, 'w', encoding='utf-8') as f:
            json.dump({'label': args.label, 'reasoning': args.reasoning, 'version': __version__,
                       'results': results}, f, indent=1, default=str)
    print(summarize(results))
    print(f"\nwrote {out}")


if __name__ == '__main__':
    sys.exit(main())
