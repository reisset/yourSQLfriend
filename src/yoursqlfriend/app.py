# Copyright 2025 Reisset
# Licensed under the Apache License, Version 2.0
# See LICENSE file for details

# Standard Library
import sqlite3
import os
import hashlib
import sys
import gc
import time
import json
import logging
import logging.handlers
import secrets
import uuid
import socket
import argparse
import webbrowser
import threading
from datetime import datetime

from html import escape as html_escape
from urllib.parse import urlsplit

# Flask
from flask import Flask, render_template, request, jsonify, session, make_response, Response, stream_with_context
from werkzeug.utils import secure_filename

# Internal modules
from yoursqlfriend import __version__ as VERSION
from yoursqlfriend.validation import validate_sql
from yoursqlfriend.database import (
    get_readonly_connection, execute_and_parse_query, calculate_file_hash,
    validate_upload_file, convert_csv_to_sqlite, execute_sql_file,
    build_rich_schema, jsonsafe_row,
    sqlite_header_journal_mode, wal_frame_count, check_database_integrity,
    QueryInterrupted, QUERY_TIMEOUT_SECONDS, is_authorizer_denial,
)
from yoursqlfriend.llm import (
    LLM_API_URL, OLLAMA_URL, OLLAMA_MODEL, REASONING_MODES, DEFAULT_REASONING,
    check_llm_available, check_ollama_available, resolve_provider_model,
    build_schema_context, build_system_prompt, build_error_correction_prompt,
    build_correction_turn, call_llm_collect, stream_llm_response, extract_sql_from_response,
    build_llm_messages, get_context_window, schema_char_budget,
)
from yoursqlfriend.grounding import probe_question_values, suggest_identifiers
from yoursqlfriend.sessions import SharedSessionInterface

# --- Paths ---

def get_data_dir():
    """Get user data directory for uploads, logs, sessions"""
    if sys.platform == 'win32':
        base = os.environ.get('APPDATA', os.path.expanduser('~'))
    else:
        base = os.path.expanduser('~')

    data_dir = os.path.join(base, '.yourSQLfriend')
    os.makedirs(data_dir, exist_ok=True)
    return data_dir

# Set up paths
BASE_PATH = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = get_data_dir()

app = Flask(__name__,
            template_folder=os.path.join(BASE_PATH, 'templates'),
            static_folder=os.path.join(BASE_PATH, 'static'))

def _load_or_create_secret_key(data_dir):
    """Return a persistent per-install secret key.

    SECRET_KEY env var wins; otherwise a random key is generated once and stored
    in the user data dir so sessions survive restarts without a hardcoded key.
    """
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key
    key_path = os.path.join(data_dir, 'secret_key')
    try:
        with open(key_path, encoding='utf-8') as f:
            key = f.read().strip()
        if key:
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    with open(key_path, 'w', encoding='utf-8') as f:
        f.write(key)
    try:
        os.chmod(key_path, 0o600)  # best-effort; no-op on Windows ACLs
    except OSError:
        pass
    return key


# --- Configuration ---
app.secret_key = _load_or_create_secret_key(DATA_DIR)
app.config['SESSION_FILE_DIR'] = os.path.join(DATA_DIR, 'sessions')
# Localhost tool: Lax blocks the session cookie on cross-site POSTs (CSRF class)
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# One shared in-memory session object per browser session, snapshotted to
# disk (sessions.py) — concurrent requests can no longer overwrite each
# other's changes, the race behind v3.17.1's lost user messages.
app.session_interface = SharedSessionInterface(app.config['SESSION_FILE_DIR'])

# --- Logging Setup ---
# Ensure upload directory exists (defined early for logging)
UPLOAD_FOLDER = os.path.join(DATA_DIR, 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Ensure logs directory exists
LOG_DIR = os.path.join(DATA_DIR, 'logs')
os.makedirs(LOG_DIR, exist_ok=True)

# Ensure sessions directory exists
os.makedirs(app.config['SESSION_FILE_DIR'], exist_ok=True)

# Configure structured logging with true daily rotation: a plain FileHandler
# with the date baked into the filename keeps writing to yesterday's file
# after midnight in a long-running session.
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.handlers.TimedRotatingFileHandler(
            os.path.join(LOG_DIR, 'analysis.log'),
            when='midnight', backupCount=30, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Log application startup
logger.info("=" * 60)
logger.info("yourSQLfriend Forensic Analysis Tool Started")
logger.info(f"Upload directory: {os.path.abspath(UPLOAD_FOLDER)}")
logger.info("=" * 60)


# --- Cross-site request hardening ---
# Browsers attach an Origin header to cross-site POSTs. Without this guard, a
# malicious web page could fire requests at http://localhost:5000 (CSRF /
# DNS-rebinding class). No tokens needed for a localhost tool: reject POSTs
# whose Origin or Host don't line up with where we're actually serving.
_LOOPBACK_HOSTS = {'localhost', '127.0.0.1', '::1'}


def _is_loopback_host(hostname):
    if not hostname:
        return False
    hostname = hostname.lower()
    return hostname in _LOOPBACK_HOSTS or hostname.endswith('.localhost')


@app.before_request
def _reject_cross_site_posts():
    if request.method != 'POST':
        return None

    request_hostname = (urlsplit(f'//{request.host}').hostname or '').lower()

    # DNS-rebinding guard: when bound to loopback (the default), the Host
    # header must be a loopback name.
    bind_host = app.config.get('BIND_HOST', '127.0.0.1')
    if bind_host in _LOOPBACK_HOSTS and not _is_loopback_host(request_hostname):
        logger.warning(f"Blocked POST with unexpected Host header: {request.host}")
        return jsonify({'error': 'Forbidden'}), 403

    # CSRF guard: cross-site POSTs carry a mismatched Origin ("null" counts —
    # it's what sandboxed/file:// pages send, never our own UI).
    origin = request.headers.get('Origin')
    if origin:
        origin_hostname = (urlsplit(origin).hostname or '').lower()
        if origin_hostname != request_hostname and not _is_loopback_host(origin_hostname):
            logger.warning(f"Blocked cross-site POST from Origin: {origin}")
            return jsonify({'error': 'Forbidden'}), 403
    return None


# LLM Provider Configuration
LLM_PROVIDER = os.environ.get('LLM_PROVIDER', 'lmstudio')  # 'lmstudio' or 'ollama'
KNOWN_PROVIDERS = ('lmstudio', 'ollama')

# --- Constants ---
MAX_HISTORY_MESSAGES = 20
# The history window is trimmed in steps of this many messages instead of
# sliding by one per turn. A one-message slide changed everything after the
# system prompt on every turn, so the provider re-read the whole history each
# time; stepped trimming keeps the prompt prefix byte-identical (cacheable)
# for HISTORY_TRIM_STEP turns at a time. The window holds between
# MAX_HISTORY_MESSAGES - HISTORY_TRIM_STEP + 1 and MAX_HISTORY_MESSAGES.
HISTORY_TRIM_STEP = 10
MAX_STORED_MESSAGES = 100


def history_window(chat_history):
    """The slice of stored history sent to the model (see HISTORY_TRIM_STEP)."""
    excess = len(chat_history) - MAX_HISTORY_MESSAGES
    if excess <= 0:
        return chat_history
    start = -(-excess // HISTORY_TRIM_STEP) * HISTORY_TRIM_STEP  # round up to a step
    return chat_history[start:]


def build_chat_messages(chat_history, schema_context):
    """System prompt + windowed, annotated history — the exact prefix shared by
    the chat turn and its SQL correction rounds (so they hit the same cache)."""
    return ([{"role": "system", "content": build_system_prompt(schema_context)}]
            + build_llm_messages(history_window(chat_history)))


def _schema_budget():
    """Schema size (chars) for the model currently serving this session —
    sized to its context window instead of a fixed 20k chars."""
    provider = session.get('llm_provider', LLM_PROVIDER)
    try:
        model = (session.get('ollama_model') or OLLAMA_MODEL) if provider == 'ollama' else None
        if provider == 'ollama' and not model:
            model = resolve_provider_model(provider)
        context_tokens = get_context_window(provider, model)
    except Exception as e:  # provider down → default budget
        logger.debug(f"Context-window lookup failed: {e}")
        context_tokens = None
    return schema_char_budget(context_tokens)


def _cached_schema_context(db_filepath):
    """The session's schema context, rebuilt when the model's budget changed
    (a different model / context length was loaded). Stable otherwise — it
    heads every prompt, so it must not change between turns."""
    budget = _schema_budget()
    cached = session.get('schema_context_cache')
    if cached and session.get('schema_context_budget') == budget:
        return cached
    context, _ = build_schema_context(db_filepath, char_budget=budget)
    session['schema_context_cache'] = context
    session['schema_context_budget'] = budget
    session.modified = True
    return context


def _session_reasoning():
    mode = session.get('reasoning')
    return mode if mode in REASONING_MODES else DEFAULT_REASONING


# --- Windows file-lock helpers ---
# SQLite/antivirus can hold a handle briefly after close; retry before giving up.

def _replace_with_retry(src, dst, attempts=5):
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt < attempts - 1:
                time.sleep(0.1)
            else:
                raise


def _remove_with_retry(path, attempts=5):
    """Best-effort removal — logs instead of raising if the file stays locked."""
    for attempt in range(attempts):
        try:
            if os.path.exists(path):
                os.remove(path)
            return
        except PermissionError:
            if attempt < attempts - 1:
                time.sleep(0.1)
            else:
                logger.warning(f"Could not remove temp file: {path}")


def update_chat_history_with_results(chat_history, sql_query, results_dict, truncated=False):
    """Attach SQL query and result preview to the last assistant message in history."""
    if chat_history:
        last_msg = chat_history[-1]
        if last_msg['role'] == 'assistant':
            last_msg['sql_query'] = sql_query
            last_msg['query_results_preview'] = results_dict[:5]
            last_msg['total_results'] = len(results_dict)
            last_msg['results_truncated'] = truncated


@app.route('/api/ollama/status', methods=['GET'])
def ollama_status():
    """
    Check if Ollama is running and return available models.
    Returns: { available: bool, models: [string], default_model: string|null, selected_model: string|null }
    """
    available, models = check_ollama_available()
    # selected_model: session pick → env override → first installed → null
    selected = session.get('ollama_model') or OLLAMA_MODEL or (models[0] if models else None)
    return jsonify({
        'available': available,
        'models': models,
        'default_model': OLLAMA_MODEL,  # null when no env override — expected by frontend
        'selected_model': selected,
    })

@app.route('/api/ollama/model', methods=['POST'])
def set_ollama_model():
    """Set the active Ollama model for this session."""
    data = request.json
    if not data:
        return jsonify({'error': 'Invalid request body'}), 400

    model = data.get('model')
    if not model:
        return jsonify({'error': 'Model name required'}), 400

    session['ollama_model'] = model
    session.modified = True
    logger.info(f"Ollama model set to: {model}")

    return jsonify({'status': 'success', 'model': model})

@app.route('/api/provider/status', methods=['GET'])
def get_provider_status():
    """Return current provider configuration and status."""
    provider = request.args.get('provider', session.get('llm_provider', LLM_PROVIDER))

    if provider == 'ollama':
        available, models = check_ollama_available()
        selected = session.get('ollama_model') or OLLAMA_MODEL or (models[0] if models else None)
        return jsonify({
            'provider': 'ollama',
            'available': available,
            'models': models,
            'selected_model': selected,
            'url': OLLAMA_URL,
            'context_length': get_context_window('ollama', selected) if available and selected else None,
        })
    else:
        # LM Studio check
        available = check_llm_available()
        return jsonify({
            'provider': 'lmstudio',
            'available': available,
            'models': [],
            'selected_model': None,
            'url': LLM_API_URL,
            'context_length': get_context_window('lmstudio') if available else None,
        })

@app.route('/service-worker.js')
def service_worker():
    """Serve service worker from root scope for PWA support.

    Version is injected from app.py so CACHE_NAME updates automatically.
    """
    sw_path = os.path.join(app.static_folder, 'service-worker.js')
    with open(sw_path, encoding='utf-8') as f:
        content = f.read()
    content = content.replace('%%VERSION%%', VERSION)
    return content, 200, {
        'Content-Type': 'application/javascript',
        'Service-Worker-Allowed': '/'
    }

@app.route('/')
def index():
    ascii_art = ''
    ascii_path = os.path.join(BASE_PATH, 'ascii.txt')
    if os.path.exists(ascii_path):
        with open(ascii_path, encoding='utf-8') as f:
            ascii_art = f.read()
    return render_template('index.html', ascii_art=ascii_art, version=VERSION)

@app.route('/api/version')
def get_version():
    """Return the application version."""
    return jsonify({'version': VERSION})

SQLITE_EXTENSIONS = ('.db', '.sqlite', '.sqlite3')


def _remove_sqlite_files(path):
    """Remove a temp database and any -wal/-shm sidecars SQLite left beside it."""
    for suffix in ('', '-wal', '-shm', '-journal'):
        if os.path.exists(path + suffix):
            _remove_with_retry(path + suffix)


@app.route('/upload', methods=['POST'])
def upload_file():
    """
    Upload and process database files with forensic integrity tracking.
    Supports: SQLite (.db, .sqlite, .sqlite3), CSV (.csv), SQL dumps (.sql)
    """
    # === VALIDATION PHASE ===
    if 'database_file' not in request.files:
        logger.warning("Upload attempt with no file part")
        return jsonify({'error': 'No file part'}), 400

    file = request.files['database_file']
    if file.filename == '':
        logger.warning("Upload attempt with empty filename")
        return jsonify({'error': 'No selected file'}), 400

    # Validate file (extension, size, emptiness)
    is_valid, error_msg, file_ext = validate_upload_file(file)
    if not is_valid:
        logger.warning(f"File validation failed: {error_msg}")
        return jsonify({'error': error_msg}), 400

    # Optional write-ahead log uploaded alongside an SQLite database
    wal_file = request.files.get('wal_file')
    if wal_file is not None and wal_file.filename:
        if file_ext not in SQLITE_EXTENSIONS:
            return jsonify({'error': 'A -wal file can only accompany an SQLite database.'}), 400
        if not wal_file.filename.lower().endswith('-wal'):
            return jsonify({'error': 'The second file must be the database\'s "-wal" file.'}), 400
    else:
        wal_file = None

    # === UPLOAD PHASE ===
    original_filename = file.filename
    secure_name = secure_filename(original_filename)
    if not secure_name:
        secure_name = f"upload_{uuid.uuid4().hex[:8]}{file_ext}"
    temp_filepath = os.path.join(UPLOAD_FOLDER, f"temp_{uuid.uuid4().hex[:8]}_{secure_name}")
    # SQLite finds a log by name: "<db>-wal" next to the database.
    temp_wal_path = temp_filepath + '-wal'

    try:
        # Save uploaded file to temp location
        file.save(temp_filepath)
        logger.info(f"File saved: {secure_name} ({os.path.getsize(temp_filepath) / (1024*1024):.2f}MB)")

        # === HASHING PHASE ===
        file_hash = calculate_file_hash(temp_filepath)
        logger.info(f"SHA256: {file_hash}")

        wal_hash = None
        if wal_file is not None:
            wal_file.save(temp_wal_path)
            if wal_frame_count(temp_wal_path) is None:
                _remove_sqlite_files(temp_filepath)
                return jsonify({'error': 'The "-wal" file is not an SQLite write-ahead log.'}), 400
            wal_hash = calculate_file_hash(temp_wal_path)
            logger.info(f"WAL SHA256: {wal_hash}")

        # Copies are content-addressed: two different evidence files with the
        # same name (msgstore.db from two phones) must never overwrite each
        # other — a session still pointing at the old path would silently
        # query the other device's data under the first file's hash. A
        # database + log pair is its own content: the same .db uploaded
        # without its log must not pick up the log through a shared path.
        content_id = file_hash if not wal_hash else hashlib.sha256(
            f"{file_hash}:{wal_hash}".encode()).hexdigest()
        final_filepath = os.path.join(UPLOAD_FOLDER, f"{content_id[:12]}_{secure_name}")

        # === FORMAT-SPECIFIC PROCESSING ===
        schema = {}
        evidence = {}  # WAL / integrity facts, reported to the user and the export

        if file_ext in SQLITE_EXTENSIONS:
            journal_mode = sqlite_header_journal_mode(temp_filepath)
            if journal_mode is None:
                _remove_sqlite_files(temp_filepath)
                return jsonify({'error': 'Invalid SQLite database: the file is not an SQLite database.'}), 400
            evidence['journal_mode'] = journal_mode
            if wal_hash:
                if journal_mode == 'wal':
                    evidence['wal_frames'] = wal_frame_count(temp_wal_path)
                    evidence['wal_hash'] = wal_hash
                else:
                    # A rollback-journal database never reads a -wal file.
                    os.remove(temp_wal_path)
                    evidence['wal_ignored'] = True
            elif journal_mode == 'wal':
                evidence['wal_missing'] = True

            # Read-only throughout: a read-write open merges the log INTO the
            # copy (it would no longer match its hash) and deletes the log.
            try:
                with get_readonly_connection(temp_filepath) as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
                    for (table_name,) in cursor.fetchall():
                        cursor.execute(f'PRAGMA table_info("{table_name}");')
                        schema[table_name] = [column[1] for column in cursor.fetchall()]
                # Partially-corrupt evidence is still evidence: warn, don't reject.
                issues = check_database_integrity(temp_filepath)
                if issues:
                    evidence['integrity_issues'] = issues
                    logger.warning(f"Integrity check reported {len(issues)} problem(s): {issues[:3]}")
                gc.collect()
                logger.info(f"SQLite validated: {len(schema)} tables found")
            except sqlite3.Error as e:
                _remove_sqlite_files(temp_filepath)
                logger.error(f"SQLite validation failed: {str(e)}")
                # Exception text can carry filesystem paths — log only.
                return jsonify({'error': 'Invalid SQLite database: the file could not be read.'}), 400

            # Move to final location (retry for Windows file lock release);
            # the log moves with it, SQLite's -shm index is rebuilt on open.
            _replace_with_retry(temp_filepath, final_filepath)
            for suffix in ('-wal', '-shm'):
                if os.path.exists(temp_filepath + suffix):
                    if suffix == '-wal' and evidence.get('wal_hash'):
                        _replace_with_retry(temp_filepath + suffix, final_filepath + suffix)
                    else:
                        _remove_with_retry(temp_filepath + suffix)

        elif file_ext == '.csv':
            # CSV file - convert to SQLite
            final_db_path = os.path.splitext(final_filepath)[0] + '.db'
            try:
                schema = convert_csv_to_sqlite(temp_filepath, final_db_path)
                final_filepath = final_db_path  # Update to use converted DB
                os.remove(temp_filepath)  # Clean up original CSV
            except Exception as e:
                if os.path.exists(temp_filepath):
                    os.remove(temp_filepath)
                logger.error(f"CSV conversion failed: {str(e)}")
                return jsonify({'error': 'CSV conversion failed: check that the file is valid CSV.'}), 400

        elif file_ext == '.sql':
            # SQL file - execute to create database
            final_db_path = os.path.splitext(final_filepath)[0] + '.db'
            try:
                schema = execute_sql_file(temp_filepath, final_db_path)
                final_filepath = final_db_path  # Update to use created DB
                os.remove(temp_filepath)  # Clean up original SQL file
            except Exception as e:
                if os.path.exists(temp_filepath):
                    os.remove(temp_filepath)
                logger.error(f"SQL execution failed: {str(e)}")
                # Our own ValueError messages (forbidden keyword, trigger) are
                # safe, actionable constants; anything else stays in the log.
                if isinstance(e, ValueError):
                    return jsonify({'error': f'SQL file rejected: {e}'}), 400
                return jsonify({'error': 'SQL file execution failed: check the file for syntax errors.'}), 400

        # === SESSION UPDATE PHASE ===
        session['db_filepath'] = final_filepath
        session['db_hash'] = file_hash
        session['original_filename'] = original_filename
        session['upload_timestamp'] = datetime.now().isoformat()
        session['file_size_bytes'] = os.path.getsize(final_filepath)
        session['evidence'] = evidence
        session['chat_history'] = []  # Reset chat history
        # Cache schema context so build_schema_context() isn't called every message.
        # build_schema_context returns (context_str, truncated) — store both.
        budget = _schema_budget()
        schema_context_str, schema_truncated = build_schema_context(final_filepath, char_budget=budget)
        session['schema_context_cache'] = schema_context_str
        session['schema_context_budget'] = budget
        session.modified = True

        logger.info(f"Database loaded successfully: {original_filename}")
        logger.info(f"Final path: {final_filepath}")
        logger.info(f"Schema: {len(schema)} tables")

        try:
            rich_schema = build_rich_schema(final_filepath)
        except sqlite3.Error as e:
            logger.warning(f"Could not build rich schema: {e}")
            rich_schema = {name: {"columns": [{"name": c, "type": "TEXT", "pk": False, "fk": None} for c in cols],
                                  "foreign_keys": [], "row_count": None, "sample_rows": []}
                           for name, cols in schema.items()}

        return jsonify({
            'schema': schema,
            'rich_schema': rich_schema,
            'metadata': {
                'filename': original_filename,
                'hash': file_hash,
                'size_mb': os.path.getsize(final_filepath) / (1024*1024),
                'tables': len(schema),
                'schema_truncated': schema_truncated,  # True → large schema, samples omitted from LLM context
                **evidence,
            }
        })

    except Exception as e:
        # Clean up on any error (retry for Windows file lock release)
        _remove_sqlite_files(temp_filepath)
        logger.error(f"Upload failed: {str(e)}", exc_info=True)
        return jsonify({'error': 'Upload processing failed due to a server error.'}), 500


@app.route('/chat_stream', methods=['POST'])
def chat_stream():
    logger.info("--- Chat Request Start ---")

    # Validate request body
    data = request.json
    if not data:
        logger.warning("Chat request with invalid JSON body")
        return jsonify({'error': 'Invalid request body'}), 400

    user_message = data.get('message')
    provider = data.get('provider', session.get('llm_provider', LLM_PROVIDER))
    if provider in KNOWN_PROVIDERS:
        # Remembered for /execute_sql's auto-correction, which has no provider
        # in its request — without this it always fell back to LM Studio.
        session['llm_provider'] = provider
    if data.get('reasoning') in REASONING_MODES:
        # Corrections reuse the chat's mode: switching modes changes the
        # rendered prompt and throws away the provider's prompt cache.
        session['reasoning'] = data['reasoning']
    reasoning = _session_reasoning()
    db_filepath = session.get('db_filepath')
    chat_history = session.get('chat_history', [])

    logger.info(f"Provider: {provider}")
    logger.debug(f"Loaded chat_history length: {len(chat_history)}")

    if not user_message:
        logger.warning("Chat request with empty message")
        return jsonify({'error': 'Empty message'}), 400

    # Health Check based on provider
    if provider == 'ollama':
        available, _ = check_ollama_available()
        if not available:
            logger.error("LLM Health Check Failed: Ollama not reachable")
            return jsonify({'error': f'Ollama is not running or not reachable at {OLLAMA_URL}. Run "ollama serve" to start it.'}), 503
    else:
        if not check_llm_available():
            logger.error("LLM Health Check Failed: LM Studio not reachable")
            return jsonify({'error': 'LM Studio is not running or not reachable at http://localhost:1234.'}), 503

    # Use cached schema context (built on upload), fall back to fresh build
    schema_context = ""
    value_hints = ""
    if db_filepath:
        try:
            schema_context = _cached_schema_context(db_filepath)
        except sqlite3.Error as e:
            logger.error(f"Database access error during schema injection: {e}")
            return jsonify({'error': "Database access error: the database could not be read."}), 500
        # Stored forms of names/numbers the question mentions ("555-201-3344"
        # → '+15552013344'). Time-boxed; empty when the question names none.
        try:
            value_hints = probe_question_values(db_filepath, user_message)
        except Exception as e:  # grounding is best-effort, never blocks a question
            logger.warning(f"Value probe failed: {e}")
        if value_hints:
            logger.info(f"Value hints for question: {value_hints.count(chr(10)) - 1} lines")

    # Append user message to history and persist it explicitly — an in-place
    # append alone never marks the session dirty, so with implicit refresh
    # writes disabled the message would be lost and the stored history would
    # start with an assistant turn (a shape qwen chat templates hard-reject).
    user_entry = {
        "role": "user",
        "content": user_message,
        "id": str(uuid.uuid4())
    }
    if value_hints:
        # Kept with the turn so it renders identically on later requests
        # (prompt-cache stability) — see build_llm_messages().
        user_entry["value_hints"] = value_hints
    chat_history.append(user_entry)
    session['chat_history'] = chat_history
    session.modified = True

    # Build messages for LLM: windowed history, metadata stripped, prior
    # assistant turns annotated with their query outcomes.
    messages_to_send = build_chat_messages(chat_history, schema_context)
    logger.info(f"Messages to send count: {len(messages_to_send)} (reasoning: {reasoning})")

    # Stream based on provider
    model = resolve_provider_model(provider, session.get('ollama_model'))
    if model:
        logger.info(f"Using {provider} model: {model}")
    return Response(
        stream_with_context(stream_llm_response(messages_to_send, provider, model, reasoning=reasoning)),
        content_type='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',   # disable nginx buffering if behind a reverse proxy
        },
    )

@app.route('/save_assistant_message', methods=['POST'])
def save_assistant_message():
    data = request.json
    if not data:
        return jsonify({'error': 'Invalid request body'}), 400

    content = data.get('content')
    token_usage = data.get('token_usage')  # Optional: may be None

    if not content:
        return jsonify({'error': 'No content provided'}), 400

    chat_history = session.get('chat_history', [])

    # Build assistant message with optional token usage
    msg_id = str(uuid.uuid4())
    assistant_message = {
        "role": "assistant",
        "content": content,
        "id": msg_id
    }
    if token_usage:
        assistant_message['token_usage'] = token_usage

    chat_history.append(assistant_message)
    # Cap stored history to prevent unbounded session growth
    if len(chat_history) > MAX_STORED_MESSAGES:
        chat_history = chat_history[-MAX_STORED_MESSAGES:]
    session['chat_history'] = chat_history
    session.modified = True  # Critical: Force session update

    return jsonify({'status': 'success', 'message_id': msg_id})

# Max LLM correction rounds after a failed query (total executions = 1 + this).
# Each round feeds the latest sqlite error back — execution-feedback correction.
MAX_SQL_CORRECTION_ROUNDS = 2


# --- Query cancellation ---
# One in-flight /execute_sql per browser session; /cancel_query sets its
# event and the SQLite progress handler stops the query within milliseconds.
_active_queries = {}  # session id -> threading.Event
_active_queries_lock = threading.Lock()


def _query_key():
    return getattr(session, 'sid', None) or 'default'


@app.route('/cancel_query', methods=['POST'])
def cancel_query():
    """Stop the running /execute_sql for this session (Stop button)."""
    with _active_queries_lock:
        event = _active_queries.get(_query_key())
    if event is not None:
        event.set()
        logger.info("Query cancel requested by user")
    return jsonify({'cancelled': event is not None})


def _interrupted_response(err):
    logger.warning(f"Query interrupted ({err.reason}): {err}")
    status = 408 if err.reason == 'timeout' else 409
    return jsonify({'error': str(err), 'interrupted': err.reason}), status


AUTHORIZER_DENIED_MESSAGE = ("Security Warning: the query uses an operation outside the read-only "
                             "policy and was blocked.")


@app.route('/execute_sql', methods=['POST'])
def execute_sql():
    data = request.json
    if not data:
        logger.warning("Execute SQL attempt with invalid JSON body")
        return jsonify({'error': 'Invalid request body'}), 400

    cancel_event = threading.Event()
    key = _query_key()
    with _active_queries_lock:
        _active_queries[key] = cancel_event
    try:
        return _execute_sql(data, cancel_event)
    finally:
        with _active_queries_lock:
            if _active_queries.get(key) is cancel_event:
                del _active_queries[key]


def _execute_sql(data, cancel_event):
    sql_query = data.get('sql_query')
    db_filepath = session.get('db_filepath')
    chat_history = session.get('chat_history', [])

    if not sql_query or not db_filepath:
        logger.warning("Execute SQL attempt missing query or database")
        return jsonify({'error': 'Missing SQL or Database'}), 400

    # Log the attempt
    logger.info(f"SQL Execution Attempt: {sql_query}")

    # SECURITY CHECK
    is_valid, error_msg = validate_sql(sql_query)
    if not is_valid:
        logger.warning(f"SQL Blocked by Validation: {error_msg} | Query: {sql_query}")
        return jsonify({'error': error_msg}), 403

    try:
        results_dict, truncated = execute_and_parse_query(db_filepath, sql_query, cancel_event=cancel_event)
        logger.info(f"SQL Executed Successfully. Rows returned: {len(results_dict)}"
                    + (" (truncated)" if truncated else ""))

        update_chat_history_with_results(chat_history, sql_query, results_dict, truncated)
        session['chat_history'] = chat_history

        return jsonify({
            'response': f"Found {len(results_dict)} results.",
            'query_results': results_dict,
            'truncated': truncated
        })

    except QueryInterrupted as qi:
        # Timeout / user cancel: not a SQL mistake — never auto-correct it.
        return _interrupted_response(qi)

    except sqlite3.Error as e:
        if is_authorizer_denial(e):
            logger.warning(f"SQL Blocked by authorizer: {e} | Query: {sql_query}")
            return jsonify({'error': AUTHORIZER_DENIED_MESSAGE}), 403
        logger.warning(f"SQL Execution Error (will attempt correction): {e} | Query: {sql_query}")

        # Auto-correction: bounded execution-feedback loop, run as a
        # continuation of the chat itself — same system prompt (schema with
        # samples), same history, same reasoning mode — so the provider's
        # prompt cache is reused and the model still sees the user's
        # question. Each round appends the model's attempt and the new sqlite
        # error, so it never loses track of what already failed.
        try:
            schema_context = _cached_schema_context(db_filepath)
            provider = session.get('llm_provider', LLM_PROVIDER)
            model = resolve_provider_model(provider, session.get('ollama_model'))
            reasoning = _session_reasoning()

            if chat_history and chat_history[-1].get('role') == 'assistant':
                messages = build_chat_messages(chat_history, schema_context)
                messages.append(build_correction_turn(
                    str(e), sql_query, suggestion=suggest_identifiers(db_filepath, e)))
            else:
                # No answer turn to continue (e.g. the save failed): standalone
                # prompt, but under the same system prompt as the chat.
                messages = [
                    {"role": "system", "content": build_system_prompt(schema_context)},
                    {"role": "user", "content": build_error_correction_prompt(
                        str(e), sql_query, '', structured=True)},
                ]

            attempted = [sql_query]

            for round_num in range(1, MAX_SQL_CORRECTION_ROUNDS + 1):
                if cancel_event.is_set():
                    raise QueryInterrupted('cancelled')

                # Constrained JSON output so the SQL is always extractable;
                # streamed internally so Stop can abort it mid-generation.
                llm_response = call_llm_collect(messages, provider=provider, model=model,
                                                use_structured_output=True, reasoning=reasoning,
                                                cancel_event=cancel_event)

                # Primary: parse the structured JSON response {"sql": "..."}
                corrected_sql = None
                try:
                    parsed = json.loads(llm_response)
                    corrected_sql = parsed.get('sql', '').strip() or None
                    if corrected_sql:
                        logger.info("SQL correction extracted via structured output")
                except (json.JSONDecodeError, AttributeError):
                    pass

                # Fallback: tolerant extraction — fenced block (any casing/tag) or bare
                # SQL. validate_sql() below guards whatever comes out.
                if not corrected_sql:
                    corrected_sql = extract_sql_from_response(llm_response)
                    if not corrected_sql:
                        raise ValueError("LLM did not return corrected SQL")
                    logger.info("SQL correction extracted via fence/bare-SQL fallback")

                logger.info(f"LLM suggested correction (round {round_num}): {corrected_sql}")

                # Same SQL as an earlier attempt → the model is stuck; stop burning rounds.
                if any(corrected_sql.strip().rstrip(';') == a.strip().rstrip(';')
                       for a in attempted):
                    raise ValueError("LLM repeated an already-failed query")

                is_valid_retry, retry_error = validate_sql(corrected_sql)
                if not is_valid_retry:
                    raise ValueError(f"Corrected SQL failed validation: {retry_error}")

                try:
                    results_dict, truncated = execute_and_parse_query(db_filepath, corrected_sql,
                                                                      cancel_event=cancel_event)
                except sqlite3.Error as round_error:
                    if is_authorizer_denial(round_error):
                        raise ValueError(f"Corrected SQL blocked by authorizer: {round_error}") from None
                    logger.warning(f"Correction round {round_num} failed: {round_error} | Query: {corrected_sql}")
                    attempted.append(corrected_sql)
                    messages.append({'role': 'assistant', 'content': llm_response})
                    messages.append(build_correction_turn(
                        str(round_error), corrected_sql, first_round=False,
                        suggestion=suggest_identifiers(db_filepath, round_error)))
                    continue

                logger.info(f"Corrected SQL executed successfully (round {round_num}). Rows returned: {len(results_dict)}")
                update_chat_history_with_results(chat_history, corrected_sql, results_dict, truncated)
                session['chat_history'] = chat_history

                return jsonify({
                    'response': f"Found {len(results_dict)} results.",
                    'query_results': results_dict,
                    'truncated': truncated,
                    'retried': True,
                    'original_sql': sql_query,
                    'corrected_sql': corrected_sql,
                    'correction_rounds': round_num
                })

            raise ValueError(f"All {MAX_SQL_CORRECTION_ROUNDS} correction rounds failed")

        except QueryInterrupted as qi:
            return _interrupted_response(qi)

        except Exception as retry_error:
            logger.error(f"SQL auto-correction failed: {retry_error} | Original query: {sql_query}")
            return jsonify({'error': f"SQL Error: {e}"}), 500

# Per-column cap for Search All Tables: bounds memory and scan work on huge
# DBs (previously unbounded DISTINCT + fetchall could buffer millions of rows).
SEARCH_MAX_VALUES_PER_COLUMN = 200
# Matching rows read per table in the one-pass scan; beyond this the result
# is flagged `capped` (a very common term would otherwise stream every row).
SEARCH_MAX_ROWS_PER_TABLE = 20_000


def _escape_like_term(term):
    """Escape LIKE metacharacters so the term matches literally (ESCAPE '\\')."""
    return term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


@app.route('/search_all_tables', methods=['POST'])
def search_all_tables():
    """
    Search for a term across all text columns in all tables.
    Returns compact format: table -> column -> matched values.
    """
    data = request.json
    if not data:
        return jsonify({'error': 'Invalid request body'}), 400

    search_term = data.get('search_term', '').strip()
    case_sensitive = data.get('case_sensitive', False)
    db_filepath = session.get('db_filepath')

    if not search_term:
        return jsonify({'error': 'Search term is required'}), 400
    if not db_filepath:
        return jsonify({'error': 'No database loaded'}), 400

    logger.info(f"Search All Tables: '{search_term}' (case_sensitive={case_sensitive})")

    capped = False
    try:
        with get_readonly_connection(db_filepath, timeout=QUERY_TIMEOUT_SECONDS) as conn:
            cursor = conn.cursor()

            # Get all tables (skip internal SQLite tables)
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
            tables = [row[0] for row in cursor.fetchall()]

            results = {}

            for table in tables:
                # Get column info for this table
                cursor.execute(f'PRAGMA table_info("{table}")')
                columns = cursor.fetchall()

                # Get all column names (SQLite is dynamically typed, search everything)
                all_columns = [col[1] for col in columns]

                if not all_columns:
                    continue

                # ONE scan per table: every column is tested in a single
                # WHERE … OR … pass. The old per-column DISTINCT queries read
                # each table once per column (20 columns = 20 full scans).
                # LIKE with escaped metacharacters = literal substring match
                # ('%'/'_' in the term are not wildcards). LIKE is ASCII
                # case-insensitive, so it over-selects candidates; the Python
                # check below applies exact-case (or full unicode-insensitive)
                # matching per cell.
                where = ' OR '.join(f"\"{col}\" LIKE ?1 ESCAPE '\\'" for col in all_columns)
                select = ', '.join(f'"{col}"' for col in all_columns)
                pattern = f'%{_escape_like_term(search_term)}%'
                distinct = {col: {} for col in all_columns}  # insertion-ordered sets
                try:
                    cursor.execute(f'SELECT {select} FROM "{table}" WHERE {where}', (pattern,))
                    rows_read = 0
                    budget_hit = False
                    while not budget_hit:
                        batch = cursor.fetchmany(500)
                        if not batch:
                            break
                        for row in batch:
                            if rows_read >= SEARCH_MAX_ROWS_PER_TABLE:
                                budget_hit = capped = True  # matching rows remain unread
                                break
                            rows_read += 1
                            for col, val in zip(all_columns, row, strict=True):
                                if val is None:
                                    continue
                                val_str = str(val)
                                if case_sensitive:
                                    if search_term not in val_str:
                                        continue
                                elif search_term.lower() not in val_str.lower():
                                    continue  # non-ASCII safety net for LIKE
                                seen = distinct[col]
                                if val_str in seen:
                                    continue
                                if len(seen) >= SEARCH_MAX_VALUES_PER_COLUMN:
                                    capped = True
                                    continue
                                seen[val_str] = None
                except sqlite3.Error as e:
                    logger.warning(f"Search error in {table}: {e}")
                    continue

                table_matches = {'total_matches': 0, 'columns': {}}
                for col, seen in distinct.items():
                    if seen:
                        # First 3 unique values for display, plus total count
                        table_matches['columns'][col] = list(seen)[:3]
                        table_matches['total_matches'] += len(seen)
                if table_matches['total_matches'] > 0:
                    results[table] = table_matches

        total = sum(t['total_matches'] for t in results.values())
        logger.info(f"Search complete: {total} matches in {len(results)} tables"
                    + (" (capped)" if capped else ""))

        return jsonify({
            'results': results,
            'total_matches': total,
            'tables_with_matches': len(results),
            'capped': capped
        })

    except QueryInterrupted:
        logger.warning(f"Search All Tables timed out after {QUERY_TIMEOUT_SECONDS}s")
        return jsonify({'error': f'Search timed out after {QUERY_TIMEOUT_SECONDS}s — '
                                 'try a more specific search term.'}), 408

    except sqlite3.Error as e:
        logger.error(f"Search All Tables Error: {e}")
        return jsonify({'error': 'Database error while searching'}), 500

def _generate_chat_html(chat_history):
    chat_html_parts = []
    # Cumulative session spend for the export label — NOT context occupancy
    # (each turn's prompt re-contains the history; see updateContextBar in ui.js).
    cumulative_tokens = 0

    for entry in chat_history:
        role = entry.get("role")
        content = entry.get("content", "")

        if role == "user":
            user_text = content.split("User Question: ")[-1] if "User Question: " in content else content
            chat_html_parts.append(f'<div class="chat-message user-message"><p>{html_escape(user_text)}</p></div>')

        elif role == "assistant":
            # Build token counter HTML if usage data exists
            token_html = ""
            token_usage = entry.get("token_usage")
            if token_usage:
                prompt_tokens = token_usage.get('prompt_tokens', 0)
                completion_tokens = token_usage.get('completion_tokens', 0)
                total_tokens = token_usage.get('total_tokens', 0)
                cumulative_tokens += total_tokens
                token_html = f'''<div class="token-counter" data-tokens="{total_tokens}">
                    <span title="Prompt: {prompt_tokens} | Completion: {completion_tokens}">{total_tokens} tokens ({cumulative_tokens} total)</span>
                </div>'''

            parts = [f"<p>{html_escape(content)}</p>"]
            if entry.get("sql_query"):
                parts.append(f"<pre><code>{html_escape(entry['sql_query'])}</code></pre>")

            preview = entry.get("query_results_preview")
            if preview:
                headers = preview[0].keys()
                table = "<table><thead><tr>" + "".join(f"<th>{html_escape(str(h))}</th>" for h in headers) + "</tr></thead><tbody>"
                for row in preview:
                    table += "<tr>" + "".join(f"<td>{html_escape(str(row[h]))}</td>" for h in headers) + "</tr>"
                table += "</tbody></table>"
                parts.append(f'<div class="results-table-container">{table}</div>')

            # Wrap in content-container with token counter
            content_html = f'<div class="content-container">{token_html}{"".join(parts)}</div>'
            chat_html_parts.append(f'<div class="chat-message bot-message">{content_html}</div>')

    return "\n".join(chat_html_parts)

@app.route('/api/row/lookup', methods=['POST'])
def row_lookup():
    """Look up rows in `table` where `column` == `value`. Parameterized; read-only.

    Used by the Row Inspector to follow foreign keys. Identifiers are
    validated against the actual schema (not substituted from user input).
    """
    data = request.json or {}
    table = data.get('table')
    column = data.get('column')
    value = data.get('value')
    try:
        limit = int(data.get('limit') or 25)
    except (TypeError, ValueError):
        return jsonify({'error': 'limit must be a number'}), 400

    db_filepath = session.get('db_filepath')
    if not db_filepath:
        return jsonify({'error': 'No database loaded'}), 400
    if not table or not column:
        return jsonify({'error': 'table and column are required'}), 400

    try:
        with get_readonly_connection(db_filepath) as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?;",
                (table,),
            )
            if not cursor.fetchone():
                return jsonify({'error': f'Unknown table: {table}'}), 400

            cursor.execute(f'PRAGMA table_info("{table}");')
            valid_cols = {row[1] for row in cursor.fetchall()}
            if column not in valid_cols:
                return jsonify({'error': f'Unknown column: {column}'}), 400

            cursor.execute(
                f'SELECT * FROM "{table}" WHERE "{column}" = ? LIMIT ?;',
                (value, max(1, min(limit, 200))),
            )
            rows = [jsonsafe_row(dict(r)) for r in cursor.fetchall()]
        return jsonify({'rows': rows})

    except sqlite3.Error as e:
        logger.error(f"Row lookup error: {e}")
        return jsonify({'error': 'Database error during row lookup'}), 500


# Session files older than this are clearly stale (cookies are
# non-permanent, so a week-old server-side session has no live client).
STALE_SESSION_MAX_AGE_SECONDS = 7 * 24 * 3600


@app.route('/clear_stored_data', methods=['POST'])
def clear_stored_data():
    """Delete stored upload copies and stale session files. User-initiated
    from the settings popover — nothing is ever deleted silently.

    Never touches: the currently loaded database, recent session files
    (including the active session), or the secret key.
    """
    active_db = session.get('db_filepath')
    active_real = os.path.realpath(active_db) if active_db else None
    freed_bytes = 0
    removed = 0

    for name in os.listdir(UPLOAD_FOLDER):
        path = os.path.join(UPLOAD_FOLDER, name)
        if not os.path.isfile(path):
            continue
        # The active database and its -wal/-shm sidecars stay.
        if active_real and os.path.realpath(path) in (active_real, active_real + '-wal', active_real + '-shm'):
            continue
        try:
            size = os.path.getsize(path)
            os.remove(path)
            freed_bytes += size
            removed += 1
        except OSError as e:
            logger.warning(f"Clear stored data: could not remove {path}: {e}")

    session_dir = app.config['SESSION_FILE_DIR']
    cutoff = time.time() - STALE_SESSION_MAX_AGE_SECONDS
    for name in os.listdir(session_dir):
        path = os.path.join(session_dir, name)
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                size = os.path.getsize(path)
                os.remove(path)
                freed_bytes += size
                removed += 1
        except OSError as e:
            logger.warning(f"Clear stored data: could not remove session file {path}: {e}")

    logger.info(f"Clear stored data: removed {removed} files, freed {freed_bytes} bytes")
    return jsonify({'removed': removed, 'freed_bytes': freed_bytes})

EXPORT_CSS = """
:root {
  --bg:#f4efe4; --bg-2:#ece6d6; --ink:#1a1815; --ink-2:#3b372f;
  --ink-3:#6e6a5e; --ink-4:#a39e8e; --line:#d4ccb8; --line-2:#bdb39d;
  --accent:#c1522b; --accent-2:#9c3f1c; --accent-wash:#f5e0d3;
  --hilite:#fceeb0; --ok:#4a7a4a;
  --serif: Georgia, 'Times New Roman', serif;
  --mono: 'JetBrains Mono', ui-monospace, monospace;
}
* { box-sizing: border-box; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: -apple-system, 'Segoe UI', Roboto, sans-serif;
  font-size: 14px; line-height: 1.55;
}
.report { max-width: 900px; margin: 0 auto; padding: 40px 32px; }
.report-header {
  border-left: 3px solid var(--accent);
  background: var(--bg-2);
  padding: 18px 22px; margin-bottom: 28px;
  border-radius: 0 4px 4px 0;
}
.report-header .kicker {
  font-family: var(--mono); font-size: 10px;
  letter-spacing: .16em; text-transform: uppercase;
  color: var(--accent); font-weight: 600;
  margin-bottom: 6px;
}
.report-header h1 {
  margin: 0 0 10px;
  font-family: var(--serif); font-weight: 500; font-size: 24px;
  letter-spacing: -.01em; color: var(--ink);
}
.report-header .meta {
  display: grid; grid-template-columns: max-content 1fr;
  gap: 2px 14px;
  font-family: var(--mono); font-size: 11px; color: var(--ink-2);
}
.report-header .meta dt { color: var(--ink-3); }
.report-header .meta dd { margin: 0; word-break: break-all; }
.chat-message {
  padding: 10px 0 16px;
  border-bottom: 1px solid var(--line);
  margin-bottom: 12px;
}
.chat-message:last-child { border-bottom: none; }
.chat-message.user-message p {
  margin: 0; font-family: var(--serif); font-size: 18px;
  color: var(--ink); font-weight: 400; line-height: 1.4;
}
.chat-message.bot-message p { margin: 0 0 8px; color: var(--ink-2); }
.chat-message.bot-message pre {
  margin: 8px 0;
  padding: 10px 14px;
  background: var(--bg-2);
  border: 1px solid var(--line);
  border-radius: 4px;
  font-family: var(--mono); font-size: 12px;
  color: var(--ink); overflow-x: auto;
}
.token-counter { font-family: var(--mono); font-size: 10px; color: var(--ink-4); margin-bottom: 4px; }
.results-table-container {
  border: 1px solid var(--line);
  border-radius: 4px;
  overflow-x: auto;
  margin: 8px 0 4px;
  background: var(--bg);
}
.results-table-container table {
  width: 100%; border-collapse: collapse;
  font-family: var(--mono); font-size: 11.5px;
}
.results-table-container th {
  text-align: left; padding: 6px 10px;
  background: var(--bg-2); color: var(--ink-3);
  font-weight: 600; border-bottom: 1px solid var(--line);
}
.results-table-container td {
  padding: 5px 10px;
  color: var(--ink-2);
  border-bottom: 1px solid var(--line);
}
.results-table-container tr:last-child td { border-bottom: none; }
.footer-note {
  margin-top: 40px; padding-top: 16px;
  border-top: 1px solid var(--line);
  font-family: var(--mono); font-size: 10px; color: var(--ink-3);
  text-align: center;
}
"""


@app.route('/export_chat', methods=['GET'])
def export_chat():
    chat_history = session.get('chat_history', [])

    # Gather Metadata (escape user-provided values for XSS prevention)
    original_filename = html_escape(session.get('original_filename', 'Unknown'))
    db_hash = session.get('db_hash', 'N/A')
    upload_timestamp = html_escape(session.get('upload_timestamp', 'N/A'))
    file_size_bytes = session.get('file_size_bytes', 0)
    export_timestamp = datetime.now().isoformat()
    hostname = html_escape(socket.gethostname())
    file_size_mb = file_size_bytes / (1024*1024)
    safe_hash = html_escape(db_hash)
    hash_abbrev = (f"{db_hash[:16]}…{db_hash[-8:]}" if len(db_hash) >= 24 else db_hash)

    # Write-ahead log and integrity facts recorded at upload (see /upload).
    evidence = session.get('evidence') or {}
    evidence_rows = ''
    if evidence.get('wal_hash'):
        wal_hash = html_escape(evidence['wal_hash'])
        evidence_rows += (f'<dt>WAL SHA-256</dt><dd title="{wal_hash}">{wal_hash[:16]}…{wal_hash[-8:]} '
                          f'({int(evidence.get("wal_frames") or 0)} frames, included)</dd>')
    elif evidence.get('wal_missing'):
        evidence_rows += ('<dt>WAL</dt><dd>database in WAL mode; no -wal file loaded — '
                          'records not yet checkpointed are not in this analysis</dd>')
    if evidence.get('integrity_issues'):
        n = len(evidence['integrity_issues'])
        evidence_rows += (f'<dt>Integrity</dt><dd>integrity_check reported {n} problem{"s" if n != 1 else ""}'
                          f'{" (first 20)" if n >= 20 else ""}; results may be incomplete</dd>')

    header_html = f"""
    <header class="report-header">
        <div class="kicker">Forensic Report</div>
        <h1>{original_filename}</h1>
        <dl class="meta">
            <dt>Size</dt><dd>{file_size_mb:.2f} MB</dd>
            <dt>SHA-256</dt><dd title="{safe_hash}">{html_escape(hash_abbrev)}</dd>
            {evidence_rows}
            <dt>Uploaded</dt><dd>{upload_timestamp}</dd>
            <dt>Exported</dt><dd>{html_escape(export_timestamp)}</dd>
            <dt>Host</dt><dd>{hostname}</dd>
            <dt>Mode</dt><dd>read-only</dd>
        </dl>
    </header>
    """

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Forensic Report — {original_filename}</title>
    <style>{EXPORT_CSS}</style>
</head>
<body>
    <div class="report">
        {header_html}
        {_generate_chat_html(chat_history)}
        <div class="footer-note">yourSQLfriend v{VERSION} · generated {html_escape(export_timestamp)}</div>
    </div>
</body>
</html>"""

    # Generate timestamped filename for the download
    safe_date = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"Analysis_Report_{safe_date}.html"

    resp = make_response(html)
    resp.headers["Content-Disposition"] = f"attachment; filename={filename}"
    return resp

@app.errorhandler(404)
def not_found_error(error):
    logger.warning(f"404 Error: {request.url}")
    return jsonify({'error': 'Resource not found'}), 404

@app.errorhandler(500)
def internal_error(error):
    logger.error(f"500 Error: {error}", exc_info=True)
    return jsonify({'error': 'Internal server error'}), 500

@app.errorhandler(Exception)
def unhandled_exception(e):
    # Full detail goes to the log only — exception text can leak paths/internals.
    logger.error(f"Unhandled Exception: {e}", exc_info=True)
    return jsonify({'error': 'Internal server error'}), 500

def main():
    parser = argparse.ArgumentParser(description='yourSQLfriend — SQLite forensic analysis tool')
    parser.add_argument('--port', type=int, default=5000, help='Port to run on (default: 5000)')
    parser.add_argument('--host', default='127.0.0.1', help='Host to bind to (default: 127.0.0.1)')
    parser.add_argument('--no-browser', action='store_true', help='Do not auto-open browser')
    args = parser.parse_args()

    # The cross-site POST guard relaxes the Host check when not bound to loopback
    app.config['BIND_HOST'] = args.host

    # Fail with a friendly message (and without firing the browser timer)
    # if the port is taken — e.g. a second instance or another dev server.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((args.host, args.port))
    except OSError:
        print(f"Error: port {args.port} on {args.host} is already in use.\n"
              f"Is yourSQLfriend already running? Try another port: yoursqlfriend --port {args.port + 1}",
              file=sys.stderr)
        sys.exit(1)
    finally:
        probe.close()

    if not args.no_browser:
        # 0.0.0.0/:: are bind addresses, not destinations — browsers won't
        # open them. Point the tab at loopback instead.
        open_host = '127.0.0.1' if args.host in ('0.0.0.0', '::') else args.host
        url = f'http://{open_host}:{args.port}'
        threading.Timer(1.5, webbrowser.open, args=[url]).start()

    app.run(
        host=args.host,
        port=args.port,
        debug=os.environ.get('FLASK_DEBUG', 'False').lower() == 'true'
    )

if __name__ == '__main__':
    main()
