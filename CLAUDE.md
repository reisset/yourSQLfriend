# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the App

```bash
# End users (installed via pipx)
yoursqlfriend                   # Launch on default port 5000
yoursqlfriend --port 8080       # Custom port
yoursqlfriend --no-browser      # Don't auto-open browser

# Developer (from git clone)
./run.sh                        # Linux/macOS
run.bat                         # Windows

# Or manually
source venv/bin/activate
pip install -e .
python -m yoursqlfriend.app
```

## Architecture

**Single-page Flask app** with vanilla JS frontend. No build step, no bundler, no framework. Installable as a PWA from Chrome/Edge/Brave. Distributed via PyPI (`pipx install yoursqlfriend`).

UI is a three-pane **Forensic Atelier** workbench: left pane = schema browser + in-session query history, center = conversation (chat + inline SQL + result tables), right = Row Inspector. Header carries the instrument cluster (model pill + ctx bar + theme toggle + settings gear). The settings popover hosts Provider/Model selectors, Replace DB, and Export. Charts, schema-diagram, and notes features were removed in the redesign.

- `src/yoursqlfriend/app.py` — Flask routes, session management, HTML export
- `src/yoursqlfriend/validation.py` — `validate_sql()`, `strip_strings_and_comments()` (SQL security boundary)
- `src/yoursqlfriend/llm.py` — LLM provider abstraction, prompts, streaming/non-streaming calls
- `src/yoursqlfriend/schema_context.py` — how the DB is described to the model: ranked tables, empty/FTS-shadow pruning, timestamp-encoding notes, value annotations, context-sized budget (`build_schema_context`, re-exported by `llm.py`)
- `src/yoursqlfriend/grounding.py` — per-question grounding: `probe_question_values()` (stored forms of names/numbers the question mentions) and `suggest_identifiers()` (did-you-mean on no-such-column/table)
- `src/yoursqlfriend/database.py` — Read-only connections, query execution, file hashing, upload handling
- `src/yoursqlfriend/static/js/` — ES modules: `app.js` (entry), `state.js`, `ui.js`, `chat.js`, `sql.js`, `upload.js`, `providers.js`, `search.js`, `inspector.js` (Row Inspector: expands selected result row, renders FK links)
- `src/yoursqlfriend/static/style.css` — Forensic Atelier theme (warm cream paper + burnt umber accent, with dark-mode variants)
- `src/yoursqlfriend/templates/index.html` — Jinja2 single-page template, loads vendored libs from `static/lib/`
- `src/yoursqlfriend/static/manifest.json` — PWA manifest (standalone display, app icons)
- `src/yoursqlfriend/static/service-worker.js` — Service worker for PWA installability + static asset caching
- `pyproject.toml` — Package metadata, dependencies, entry point
- `run.sh` / `run.bat` — Dev launcher scripts (venv setup, editable install, app launch)
- `install.sh` / `install.ps1` — One-line installers (pipx-based, no git required)
- `evals/` — accuracy eval: 5 synthetic forensic DBs (Chrome, iOS sms.db, WhatsApp, Skype, Windows notifications), 40 questions with gold SQL, `run_eval.py` drives the real pipeline against the live LLM. **Run it (before/after) when touching prompts, schema context or grounding** — see `evals/README.md`
- `ROADMAP.md` — research-backed future work (agentic probe loop, dual-model mode) and ideas already evaluated/ruled out — check before proposing accuracy features

### Request Flow

1. User types natural language question → `POST /chat_stream` → response is `text/event-stream` (proper SSE)
2. Backend builds schema context (`build_schema_context()` in `schema_context.py`, cached in the session: tables in rank order with DDL, row count, FKs, `-- time:` notes and up to 3 sample rows; empty/FTS-shadow tables by name only; sized to the model's context window) and system prompt with decision framework. Names/numbers in the question are looked up (`probe_question_values()`) and their stored forms appended to the user turn
3. LLM streams tokens → backend yields `event: token` frames, plus `event: thinking` frames for a reasoning model's thinking (LM Studio `reasoning_content`, Ollama `thinking`); sends `event: done` with token-usage JSON once complete; `event: error` on failure. Periodic `: keep-alive` comments prevent proxy drops during slow generation.
4. Frontend accumulates `event: token` chunks into `fullResponse`, renders progressively. `event: thinking` only drives the status bar ("Thinking… (N tokens)") — never part of the answer. On `event: done`: updates token counter. On `event: error`: renders error UI.
5. Frontend extracts SQL from `fullResponse` with a tolerant regex (case-insensitive `sql`/`sqlite` tags, single-line fences), calls `/execute_sql` for validation + execution
6. On `sqlite3.Error`: backend runs an execution-feedback correction loop (up to `MAX_SQL_CORRECTION_ROUNDS` in `app.py`, currently 2 rounds) **as a continuation of the chat**: the exact chat prompt (`build_chat_messages()`: same system prompt with the cached sample-row schema, same windowed history ending in the saved answer) plus a `build_correction_turn()` user turn carrying the sqlite error. Same reasoning mode as the chat. This reuses the provider's prompt cache (measured 9.6s → 2.7s fast / 8.5s → 4.6s thorough) and keeps the user's question in view. Later rounds append the model's attempt + the new error to the same thread; a repeated suggestion breaks the loop early. The call is `call_llm_collect()`: grammar-constrained JSON (`{"sql": "..."}`), streamed internally so Stop (`cancel_event`) aborts it, and only provider *silence* times it out (never a fixed total). Fallback is `extract_sql_from_response()` in `llm.py` (tolerant fences → untagged fence → bare SQL — everything extracted still passes `validate_sql()`); frontend shows collapsible "Auto-corrected" badge

## Key Constraints

- **Read-only databases**: All connections use `mode=ro` + `PRAGMA query_only = ON`. `get_readonly_connection()` is a context manager that closes on exit — always use `with`. Route every DB read through it: it also installs the layers below
- **SQLite authorizer is the security boundary** (`_readonly_authorizer` in `database.py`): allowlist of SELECT/READ/RECURSIVE, functions (minus `load_extension`/`fts3_tokenizer`), and introspection pragmas (settable pragmas only in read form). Denials surface as `sqlite3.DatabaseError: not authorized` → `/execute_sql` returns 403 and never auto-corrects them. `validate_sql()` is a readable-error pre-filter, not the boundary. `.sql` imports run under their own authorizer denying attach (incl. `VACUUM INTO`), triggers and extension loading
- **Double-quoted string literals are disabled** (`SQLITE_DBCONFIG_DQS_DML` off, needs Python 3.12+): `"x"` is always an identifier, so a misspelled quoted column raises "no such column" instead of silently becoming the string 'x'. Prompts tell the model string values use single quotes. Don't re-enable it
- **Query timeout / cancel**: pass `timeout=` / `cancel_event=` to `get_readonly_connection`/`execute_and_parse_query`; a progress handler stops the query and `QueryInterrupted` is raised. It is deliberately NOT a `sqlite3.Error` — interrupted queries must never reach the correction loop. `/execute_sql` registers a per-session cancel event (`_active_queries`) that `POST /cancel_query` sets; the Stop button calls it while `state.sqlRunning`. `QUERY_TIMEOUT` env var (default 120s)
- **Values are never altered**: CSV import (`convert_csv_to_sqlite`, stdlib only) types a column INTEGER/REAL only if every value round-trips exactly, else TEXT (leading zeros, `1.50`, `+7` stay text). `jsonsafe_value()` sends ints beyond 2^53 as exact strings (JS would round them). Never reintroduce lossy type inference
- **Result truncation is a contract**: `execute_and_parse_query()` returns `(rows, truncated)`; `/execute_sql` responses carry `truncated: bool` and the frontend renders a warning banner + `_TRUNCATED` CSV filename. Never reintroduce a silent row cap
- **BLOBs must never reach jsonify raw**: every JSON row path (`execute_and_parse_query`, `build_rich_schema` samples, `/api/row/lookup`) routes cells through `jsonsafe_row()` in `database.py` — bytes become `<BLOB n bytes, hex ...>` placeholders (leading hex keeps file signatures readable). A new route that returns DB rows must do the same or forensic DBs (Skype, iOS) will 500 it
- **Search All Tables**: ONE scan per table (`WHERE c1 LIKE ?1 OR c2 LIKE ?1 …`) — never one query per column (5.2× slower on a 16-column table). LIKE terms are escaped (`_escape_like_term`) so `%`/`_` match literally; case sensitivity is enforced in Python, not GLOB; distinct values capped per column at `SEARCH_MAX_VALUES_PER_COLUMN` and matching rows per table at `SEARCH_MAX_ROWS_PER_TABLE`, either cap sets the `capped` response flag
- **SQL validation** (`validate_sql()`): Strips string literals and comments first, then checks allowed statement starts (SELECT/WITH/EXPLAIN/PRAGMA) and blocks the forbidden keywords (statement-form `REPLACE` only — `replace()` the function is allowed). Multi-statement queries rejected. A pre-filter for readable errors; the authorizer is the real boundary
- **Cross-site POST guard**: a `before_request` hook in `app.py` rejects POSTs whose `Origin` or `Host` header isn't loopback/matching (CSRF + DNS-rebinding defense; session cookie is `SameSite=Lax`). Route tests that POST must not set a foreign `Origin`/`Host` header, or they'll get 403
- **Stop button / abort causes**: while streaming, the Send button becomes Stop. Every abort sets `abortCause` on `state.activeStreamController` (`'user'` | `'watchdog'` | `'superseded'`); a user stop, mid-stream disconnect, or watchdog stall all keep and save the partial text and **never execute SQL from a truncated response**. In the `finally`, composer reset runs only for the stream that still owns `state.activeStreamController`; session saves are best-effort (`saveAssistantMessage()` — a failed save must never destroy a rendered answer or block SQL execution). Preserve these contracts when touching `chat.js`
- **Slow model ≠ dead connection**: the frontend watchdogs (90s pre-first-event / 120s idle) measure *transport* liveness — re-armed by any received bytes, keep-alives included. The backend pumps provider lines through a reader thread (`_iter_lines_with_keepalive` in `llm.py`) so `: keep-alive` comments flow every 15s **even during prefill**, when the provider is completely silent. Prefill of a 10k-token schema prompt can take minutes on slow hardware — never reintroduce a hard first-token deadline. The only wedged-provider guard is the stream read timeout `LLM_STREAM_READ_TIMEOUT` (default 600s, env-overridable). A pinned status notice appears after 45s without a first event
- **Reduced motion**: `@media (prefers-reduced-motion: reduce)` in `style.css` suppresses all animations *except* `.status-shimmer` — that exemption is deliberate (essential progress indicator; Windows commonly reports reduce because "Animation effects" ships disabled). Don't re-suppress it
- **Pane-header alignment**: the three pane headers (sidebar search row, `.cp-head`, `.rp-head`) share the `--pane-head-h` token so their bottom rules stay pixel-aligned — change the token, never individual header heights
- **Contrast tokens**: `--ink-3`/`--ink-4` are tuned to ≥4.5:1 WCAG AA against `--bg`/`--bg-2` in both themes; don't lighten them for aesthetics
- **Session secret**: random per-install key persisted at `DATA_DIR/secret_key` (`SECRET_KEY` env var overrides). Never reintroduce a hardcoded fallback
- **Error responses**: the global exception handler returns a generic message; never echo `str(e)` to the client — exception text goes to the log only
- **Schema-context budget & ranking** (`schema_context.py`): budget = `schema_char_budget(context_window)` — 30% of the provider-reported window at 2.2 chars/token (measured on qwen3.8), 20k chars when unknown; the session caches it with `schema_context_budget` and rebuilds when a different model/window is loaded (`_cached_schema_context()` in `app.py`). Tables are ranked (row count, FK degree, has timestamps); every table starts as a one-line column list and is upgraded in rank order to DDL, then samples — lower-ranked tables lose detail first, nothing is cut mid-DDL (hard cut with a marker only for thousands of tables). Empty tables and FTS/R*Tree shadow tables are listed by name only. Bigger schema = slower *first* question per DB (measured 28s vs 13s prefill, 20k vs 9k tokens); later turns hit the prompt cache (~2s)
- **Timestamp notes** (`-- time:` lines, `classify_time_values()`): integer columns with a time-like name whose sampled values decode to 2001–2036 under exactly one encoding (Unix s/ms/µs/ns, Cocoa s/ns, WebKit µs, FILETIME, Julian day) get the encoding plus the exact SQLite date-time *and* calendar-day expressions. The encoding windows are disjoint by construction (tested) — widen one only after checking overlaps. Notes sit outside the sample block so they survive budget pressure
- **Question value hints** (`grounding.probe_question_values`): identifier-like terms (quoted strings, proper nouns, phone numbers → trailing 10 digits, emails, domains, file names, CamelCase brands → also first word) are looked up in text columns, one scan per table, 3s budget. Stored on the *user* history entry as `value_hints` and rendered by `build_llm_messages()` on every later turn (cache stability) — never recompute them per request. Inside `<<UNTRUSTED_DATA>>`. A term with no match is reported as "not stored literally … may be stored differently" — never phrase it as proof of absence (eval: "ProtonMail → not found" made the model deny ProtonMail use; data had `proton.me`)
- **Did-you-mean**: correction turns carry `suggest_identifiers()` output for no-such-column/table errors (exact column in another table first, then difflib near-misses)
- **Value annotations** (`_build_value_annotations` in `schema_context.py`): enum-like TEXT and INTEGER columns (non-PK) get their real distinct values listed (`-- values of table.col: 'a', 'b'` / `-- values of table.col: 1, 2, 3`) inside the `<<UNTRUSTED_DATA>>` markers — guarded by the `VALUE_ANNOTATION_*` constants (≤12 distinct, ≤40 chars, tables ≤50k rows). Annotation lines are raw DB content: keep them inside the untrusted markers and routed through `_safe_sample_val()`
- **Query-outcome feedback** (`build_llm_messages` in `llm.py`): prior assistant turns carrying result metadata get an ephemeral `[Query outcome: N rows returned]` annotation plus a ≤3-row preview inside `<<UNTRUSTED_DATA>>` markers (cells via `_safe_sample_val()`) when sent to the LLM. **Every** result keeps its preview so earlier messages render identically on every later turn — never make annotations depend on later turns (e.g. "latest only"): that rewrites history each turn and breaks the prompt cache. This is context only — never an auto-retry trigger (ROADMAP.md: an empty result can be the forensically correct answer). Stored session history is never mutated
- **Prompt-cache stability is a feature**: local providers (LM Studio, Ollama) reuse their KV cache only for an identical prompt *prefix*. Keep the system prompt + schema first and deterministic; the history window is trimmed in `HISTORY_TRIM_STEP` steps (`history_window()`), not slid by one; corrections continue the chat prompt; the reasoning mode must match between a chat turn and its corrections (switching changes the rendered template). Measure with time-to-first-token when touching prompt assembly
- **Reasoning mode** (`REASONING_MODES` in `llm.py`, settings popover "Reasoning"): `thorough` = model default; `fast` = LM Studio `reasoning_effort: "none"` / Ollama `think: false` (the only LM Studio switch that actually disables qwen3.x thinking — `enable_thinking`, `"low"`, `/no_think` were ignored). Sent with each `/chat_stream`, stored in `session['reasoning']`, reused by corrections
- **CTX bar semantics**: the header bar shows the *last* turn's `total_tokens` against the provider-reported context window (`get_context_window()` in `llm.py`, surfaced via `/api/provider/status` `context_length`, 60s cache). Never reintroduce cumulative summing across turns — each turn's prompt already re-contains the whole history. When the provider can't report a window, the frontend falls back to a 32k estimate and marks the tooltip `~`
- **PRAGMA table names must be double-quoted**: `PRAGMA table_info("table_name")` — not single quotes
- **Version**: `pyproject.toml` `version` is the single source of truth. Read at runtime via `importlib.metadata` in `__init__.py`. On release, update `pyproject.toml` version and add a `CHANGELOG.txt` entry. Template cache-bust `?v=` and service worker `CACHE_NAME` are injected automatically.
  - **PyPI release**: a GitHub Actions workflow (`.github/workflows/publish.yml`) publishes to PyPI automatically when a `v*` tag is pushed. Do not run `twine` or `python -m build` manually. Release steps: bump `pyproject.toml` version, update `CHANGELOG.txt`, commit and push to `main`, then `git tag vX.Y.Z <commit-sha> && git push origin vX.Y.Z`.
  - **Git authorship**: commit with the repo-local `user.email` (a GitHub noreply address, already configured). The public history was deliberately scrubbed of personal email addresses — never commit with one.
  - **Editable-install gotcha**: `pip install -e .` writes dist-info metadata at install time and does *not* re-read `pyproject.toml` on subsequent imports. After bumping the version, refresh the dev venv with `pip install -e . --force-reinstall --no-deps` — otherwise `importlib.metadata.version()` will keep returning the old version, and the template will inject stale `?v=` cache-bust tokens. Only affects contributors; pipx users always get fresh metadata.
- **User data**: stored in `~/.yourSQLfriend/` (Linux/macOS) or `%APPDATA%\.yourSQLfriend\` (Windows). Upload copies are content-addressed (`uploads/<sha256[:12]>_<name>`) so same-named evidence files never overwrite each other. The settings popover's "Clear stored data" (`POST /clear_stored_data`) deletes upload copies (never the active DB) and 7-day-stale session files. `tests/conftest.py` points `UPLOAD_FOLDER` at a temp dir for every test (autouse) — never let tests touch the real data dir
- **Session state**: Server-side filesystem sessions with `SESSION_REFRESH_EACH_REQUEST = False` — the session file is written **only** when `session.modified` is set, so every mutation must assign the key (`session['x'] = ...`) or set `session.modified = True` explicitly. Never rely on in-place mutation of a nested object (e.g. `chat_history.append(...)`) persisting on its own: before this was disabled, the implicit every-request rewrite let the read-only status poll clobber a chat request's concurrent write and silently drop user messages (v3.17.1)
- **LLM message shape**: the first non-system message sent to a provider must be a `user` turn — qwen chat templates hard-fail on assistant-before-first-user ("No user query found in messages"). `build_llm_messages()` guarantees this by dropping leading assistant turns (covers corrupted stored histories and the `MAX_HISTORY_MESSAGES` slice landing mid-exchange); route all provider payload assembly through it
- **Provider stream errors are surfaced, never swallowed**: LM Studio streams failures as an SSE `error` frame over HTTP 200; Ollama as an `{"error": ...}` line. `stream_llm_response` converts both to `event: error`, and a stream that ends with **zero** tokens and no terminal signal is also an error — a bare `done` there renders as the app silently ignoring the user. A stream that dies after emitting tokens still ends with `done` (partial text is never discarded)
- **Grid.js table limit**: 2000 rows max for performance

## LLM Provider Setup

Supports LM Studio (OpenAI-compatible API at `localhost:1234`) and Ollama (`localhost:11434`). Configured via env vars `LLM_PROVIDER`, `LLM_API_URL`, `OLLAMA_URL`, `OLLAMA_MODEL`, `LLM_STREAM_READ_TIMEOUT` (max provider silence in seconds, default 600 — raise on very slow hardware). Provider status polled every 30 seconds from frontend.

- **LM Studio**: current LM Studio builds return **400 Bad Request if the payload has no `model` id** (older builds ignored it). `resolve_lmstudio_model()` queries `/v1/models` at call time, skips embedding models, and the field is omitted when unresolvable so old builds still work. Do not remove the model field from the payload.
- **Reasoning models via LM Studio** (e.g. qwen3.6) can finish with an empty `content` and the real answer in `reasoning_content`; `_extract_llm_content()` falls back to it. Keep that fallback when touching response parsing.
- **Ollama**: model resolved at call time via `resolve_ollama_model()` — priority: user's session pick → `OLLAMA_MODEL` env var → first installed model → `None`. Both providers go through `resolve_provider_model()` at the two call sites in `app.py`. No model name is hardcoded; the codebase never goes stale. Run `ollama list` to see what's installed. The SQL auto-correction retry passes a JSON schema object in `format` (grammar-constrained output) — this requires **Ollama ≥ 0.5**. Older builds accept only `format: "json"` and may reject the schema; the retry degrades gracefully via the extraction fallback in that case.
- **Tests must mock model resolution**: route tests for the retry path patch `yoursqlfriend.app.resolve_provider_model` (alongside `call_llm_collect`) — otherwise the suite makes real HTTP calls to localhost:1234 and slows/flakes. `tests/conftest.py` stubs `app.get_context_window` (autouse) for the same reason — the schema budget would otherwise depend on whatever model is loaded.

## Dependencies

Python 3.12+ (required for `sqlite3.Connection.setconfig`): Flask, requests, Flask-Session (declared in `pyproject.toml`). pandas was removed in v3.18.0 — don't add heavy deps for what the stdlib does

Frontend (vendored in `src/yoursqlfriend/static/lib/`): Grid.js, Highlight.js, Marked.js, DOMPurify. Exact versions + source URLs live in `static/lib/VERSIONS.md` — when swapping a lib file, update that table and bump the app version (the service worker caches `/static/lib/` cache-first, keyed by app version, so users only get the new file after a bump). DOMPurify is the XSS boundary for all LLM-rendered markdown; keep it current.

## Tests

```bash
pip install -e .
python -m pytest tests/ -v
ruff check .
```

396 pytest cases: SQL validation (72), Flask routes (84), LLM module (121), database (58), schema context + grounding (61). Ruff is configured in `pyproject.toml` (`E/F/W/B/UP`, lint-only — no formatter); keep `ruff check .` clean.

For end-to-end verification (launch the app, upload a DB, drive chat/stop/focus flows in a real browser against a local LLM), follow the recipe in `.claude/skills/verify/SKILL.md`.

**CI**: `.github/workflows/test.yml` runs pytest (Ubuntu + Windows, Python 3.12 + 3.13), ruff, and a wheel packaging smoke test (`scripts/wheel_smoke_test.py` builds the wheel, installs it in a clean venv, and verifies templates/static/service-worker are served — editable installs can't catch missing data files). `publish.yml` gates the PyPI publish on passing tests, the same wheel smoke test, and a tag↔`pyproject.toml` version match — a mismatched or failing `v*` tag will not release.
