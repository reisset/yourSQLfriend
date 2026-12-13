# Accuracy eval set

A measuring stick for text-to-SQL accuracy on realistic forensic artifacts: 40 plain-English
questions (8 per database) with gold SQL, run against five synthetic SQLite databases that
imitate real evidence files.

```bash
python evals/build_fixtures.py      # writes evals/fixtures/*.db (deterministic, ~6 MB total, stdlib only)
python evals/check_gold.py          # runs every gold_sql, prints row counts; --show prints answers
```

`evals/fixtures/` is git-ignored. Rebuild it at any time: the same seed gives byte-identical files.

## Databases

| File | Imitates | Timestamp encoding | Traps |
|---|---|---|---|
| `chrome_history.db` | Chrome `History` (urls, visits, downloads, keyword_search_terms, clusters, annotations…) | WebKit µs since 1601-01-01 | `visits.transition` bitmask (core type in low byte, qualifier bits high; server redirects stored as negative ints) |
| `sms.db` | iOS Messages (`message` with ~95 columns, handle, chat, attachment, junction tables, Recently Deleted tables, triggers) | Cocoa **ns** since 2001-01-01 (`attachment.created_date` in Cocoa **seconds**) | same number has an iMessage and an SMS handle; tapbacks are message rows; `date` column name; `date_read = 0` = unread |
| `msgstore.db` | Android WhatsApp (modern `message`/`jid`/`chat` schema, FTS4 `message_ftsv2` + shadow tables, ~60 junk tables, a view) | Unix **ms** | phone numbers only via `jid.user`; group names in `chat.subject`; `message_type` codes |
| `skype_main.db` | legacy Skype `main.db` (wide Contacts/Accounts/Calls/CallMembers, Messages, Transfers, Conversations, Participants, legacy Chats…) | Unix **seconds** | people referenced by skypename (`live:mwebb_77`) while questions use full names; `Calls.partner_handle` empty |
| `wpndatabase.db` | Windows push notifications (`Notification`, `NotificationHandler`, `WNSPushChannel`…) | Windows FILETIME (100 ns since 1601-01-01) | apps stored as AUMIDs; sender names only inside toast XML `Payload`; `[Order]`/`[Group]` keyword column names |

All event timestamps fall between 2025-06-01 and 2026-11-30 and only between 08:00 and 16:00 UTC,
so a calendar-day answer is the same in any timezone from UTC-8 to UTC+8. Questions never mention
timezones; gold SQL computes dates in UTC.

Recurring planted entities: `+15552013344` (asked as "(555) 201-3344"), `+15559087766`,
`k.oduya@icloud.com`, Marcus Webb (`live:mwebb_77` on Skype, toast sender on Windows), group chats
"Lake House 🏡", "Family 👨‍👩‍👧", "Shipment crew", "Project Falcon", ProtonMail (`proton.me`),
`invoice_2026_0417.pdf`.

## questions.json

`{"id", "db", "question", "gold_sql", "category", "order_matters", "notes"}`. `order_matters` is
true only for explicit "top N, most to least" questions. `notes` explains the trap and, for
single-value answers, states the expected value.

| Category | Tests |
|---|---|
| `timestamp` (10) | converting the native encoding for day/month filters or date display |
| `literal` (7) | the question names a value in human form ("(555) 201-3344", "ProtonMail", "Microsoft Teams", "Marcus Webb") that is stored differently |
| `enum` (7) | code values: Chrome transition bitmask, download state, tapback types, WhatsApp message_type, Skype Transfers type/status, Conversations type, notification Type |
| `join` (4) | junction tables (chat_handle_join, group_participant_user, Participants, WNSPushChannel) |
| `aggregate` (5) | counts / sums / top-N |
| `latest` (5) | latest-per-group |
| `negative` (2) | `expected-empty` in notes: the correct answer is zero rows; the model must not substitute near-miss data |

When comparing a model's result to gold, compare result sets (ignore column names and extra
columns where reasonable; respect row order only when `order_matters` is true).

## Running the eval

```bash
python evals/run_eval.py --label mychange --reasoning fast       # or --reasoning thorough
python evals/run_eval.py --compare evals/results/A.json evals/results/B.json
python evals/run_eval.py --rescore evals/results/A.json            # after a scorer fix; no LLM
```

`run_eval.py` drives the **real app pipeline** through Flask's test client (upload → `/chat_stream`
→ SQL extraction exactly as `static/js/sql.js` does it → `/save_assistant_message` →
`/execute_sql`, auto-correction included) against the live provider (LM Studio by default). Each
question gets a fresh session; the app's data dir is redirected to a temp folder. To measure another
version of the app, point `PYTHONPATH` at that checkout's `src/` (e.g. a `git worktree` of the last
release).

Scoring: every gold column must appear among the predicted columns (extra columns are fine), full
timestamps count as their calendar day, repeated rows are compared as distinct rows for list
questions, and `gold_sql_alt` lists equally valid answers (contacts by display name *or* username).
Results and logs go to `evals/results/` and `evals/*.log` (git-ignored).

Reference numbers — qwen3.8-27B Q4_K_S, 50k context, LM Studio (Dec 2026):

| Version | Fast | Thorough |
|---|---|---|
| v3.18.0 | 24/40 (60%) | 30/40 (75%) — median 36.7s/question |
| v3.19.0 | 34/40 (85%) | 36/40 (90%) — median 25.0s/question |

Per category (v3.18.0 → v3.19.0, thorough): timestamp 7→10/10, literal 6→7/7, join 3→4/4,
latest 3→4/5, enum 4→5/7. Remaining misses are mostly undocumented code meanings (Skype
`Transfers.status`, Chrome `downloads.state`) that the data alone can't reveal.
