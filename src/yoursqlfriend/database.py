"""Database operations: connections, queries, file hashing, format conversion."""

import csv
import sqlite3
import os
import hashlib
import math
import re
import logging
import time
from contextlib import contextmanager

from yoursqlfriend.validation import strip_strings_and_comments

logger = logging.getLogger(__name__)

FORBIDDEN_SQL_FILE_KEYWORDS = [
    "DROP DATABASE", "DROP SCHEMA", "TRUNCATE DATABASE",
    "ATTACH", "LOAD_EXTENSION",
    # VACUUM INTO '<path>' writes a database file to an arbitrary location —
    # a file-write primitive in an untrusted evidence dump.
    "VACUUM",
]
MAX_UPLOAD_SIZE_BYTES = 1024 * 1024 * 1024
MAX_RESULT_ROWS = 2000
JS_MAX_SAFE_INTEGER = 2 ** 53 - 1  # Number.MAX_SAFE_INTEGER

# Wall-clock cap for one query (user/LLM SQL, Search All Tables). A runaway
# cross join on a large evidence DB would otherwise pin a thread and a CPU
# core forever. Override for very large DBs: QUERY_TIMEOUT=600 yoursqlfriend
QUERY_TIMEOUT_SECONDS = int(os.environ.get('QUERY_TIMEOUT', '120'))
# The progress handler runs every N SQLite VM instructions — cheap, and
# fine-grained enough that a cancel/timeout lands within milliseconds.
PROGRESS_HANDLER_INTERVAL = 10_000


# --- Read-only authorizer ---------------------------------------------------
# The authorizer is SQLite's own compile-time permission hook: every table
# read, function call and pragma in a statement is checked against it before
# the statement can run. It is the precise security boundary; the keyword
# pre-filter in validation.py only exists to give readable error messages.

# Introspection pragmas: read-only whatever their argument (table_info('t')).
_READONLY_PRAGMAS = {
    'table_info', 'table_xinfo', 'table_list', 'index_list', 'index_info',
    'index_xinfo', 'foreign_key_list', 'foreign_key_check', 'database_list',
    'collation_list', 'function_list', 'module_list', 'pragma_list',
    'compile_options', 'integrity_check', 'quick_check', 'page_count',
    'freelist_count', 'data_version',
}
# Settable pragmas: allowed only in their read form (no value assigned).
_QUERY_FORM_PRAGMAS = {
    'user_version', 'application_id', 'schema_version', 'encoding',
    'journal_mode', 'auto_vacuum', 'page_size', 'query_only',
}
_FORBIDDEN_FUNCTIONS = {'load_extension', 'fts3_tokenizer'}


def _readonly_authorizer(action, arg1, arg2, db_name, trigger):
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_DENY if (arg2 or '').lower() in _FORBIDDEN_FUNCTIONS else sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA:
        name = (arg1 or '').lower()
        if name in _READONLY_PRAGMAS or (name in _QUERY_FORM_PRAGMAS and arg2 is None):
            return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def is_authorizer_denial(error):
    """True when a sqlite3 error came from the read-only authorizer."""
    return 'not authorized' in str(error).lower()


class QueryInterrupted(Exception):
    """A query was stopped by the timeout or a user cancel.

    Deliberately NOT a sqlite3.Error: an interrupted query is not a SQL
    mistake, so it must never feed the LLM auto-correction loop.
    """

    def __init__(self, reason, timeout=None):
        self.reason = reason  # 'timeout' | 'cancelled'
        self.timeout = timeout
        if reason == 'timeout':
            msg = (f"Query timed out after {timeout:g}s and was stopped. Try a narrower query "
                   f"(add a WHERE or LIMIT), or raise QUERY_TIMEOUT for very large databases.")
        else:
            msg = "Query cancelled."
        super().__init__(msg)


def jsonsafe_value(v):
    """Make a SQLite cell value JSON-serializable.

    BLOBs (bytes) crash jsonify; real forensic databases are full of them
    (avatars, thumbnails, protobufs). Render a placeholder that preserves
    the forensic signal: size plus the leading bytes as hex, so a file
    signature (89504e47 = PNG) is still recognizable at a glance.
    """
    if isinstance(v, bytes):
        if not v:
            return '<BLOB 0 bytes>'
        return f"<BLOB {len(v)} bytes, hex {v[:8].hex()}{'…' if len(v) > 8 else ''}>"
    # JSON numbers are IEEE doubles in the browser: 64-bit IDs beyond 2^53
    # get silently rounded (…678 and …679 both display as …680). Send them
    # as exact decimal strings. SQLite's column affinity still matches the
    # string against an INTEGER column in Row Inspector lookups.
    if isinstance(v, int) and not isinstance(v, bool) and abs(v) > JS_MAX_SAFE_INTEGER:
        return str(v)
    return v


def jsonsafe_row(row_dict):
    """Apply jsonsafe_value to every cell of a row dict."""
    return {k: jsonsafe_value(v) for k, v in row_dict.items()}


@contextmanager
def get_readonly_connection(db_filepath, timeout=None, cancel_event=None):
    """Yield a read-only SQLite connection, hardened for untrusted SQL.

    Use as a context manager: with get_readonly_connection(path) as conn:
    The connection is closed on exit (sqlite3's own context manager only
    ends the transaction — it does not close, which lingers file handles
    on Windows).

    Layers: mode=ro + query_only + the read-only authorizer, and double-
    quoted string literals disabled (DQS) so a misspelled "column" raises
    "no such column" instead of silently becoming the string 'column' —
    which returned plausible-looking wrong results and never triggered
    auto-correction.

    timeout (seconds) / cancel_event (threading.Event): when given, a
    progress handler stops the running query and QueryInterrupted is raised.
    """
    conn = sqlite3.connect(f"file:{db_filepath}?mode=ro", uri=True)
    tripped = {}
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
        conn.set_authorizer(_readonly_authorizer)
        if timeout or cancel_event is not None:
            deadline = time.monotonic() + timeout if timeout else None

            def _progress():
                if cancel_event is not None and cancel_event.is_set():
                    tripped['reason'] = 'cancelled'
                    return 1
                if deadline is not None and time.monotonic() > deadline:
                    tripped['reason'] = 'timeout'
                    return 1
                return 0

            conn.set_progress_handler(_progress, PROGRESS_HANDLER_INTERVAL)
        try:
            yield conn
        except sqlite3.OperationalError as e:
            if tripped:
                raise QueryInterrupted(tripped['reason'], timeout) from e
            raise
    finally:
        conn.close()


def build_rich_schema(db_filepath, sample_rows=3):
    """Return schema with column types, PKs, FKs, row counts, and sample rows.

    Shape per table:
        {
          "columns": [{"name": str, "type": str, "pk": bool, "fk": {...} | None}, ...],
          "foreign_keys": [{"column": str, "ref_table": str, "ref_column": str}, ...],
          "row_count": int,
          "sample_rows": [{col: val, ...}, ...]
        }
    """
    out = {}
    with get_readonly_connection(db_filepath) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%';"
        )
        table_names = [row[0] for row in cursor.fetchall()]

        for table_name in table_names:
            cursor.execute(f'PRAGMA foreign_key_list("{table_name}");')
            fk_raw = cursor.fetchall()
            fk_by_col = {fk[3]: {"ref_table": fk[2], "ref_column": fk[4]} for fk in fk_raw}
            foreign_keys = [
                {"column": col, "ref_table": v["ref_table"], "ref_column": v["ref_column"]}
                for col, v in fk_by_col.items()
            ]

            cursor.execute(f'PRAGMA table_info("{table_name}");')
            columns = []
            for col in cursor.fetchall():
                name = col[1]
                columns.append({
                    "name": name,
                    "type": (col[2] or "TEXT"),
                    "pk": bool(col[5]),
                    "fk": fk_by_col.get(name),
                })

            try:
                cursor.execute(f'SELECT COUNT(*) FROM "{table_name}";')
                row_count = cursor.fetchone()[0]
            except sqlite3.Error:
                row_count = None

            try:
                cursor.execute(f'SELECT * FROM "{table_name}" LIMIT ?;', (sample_rows,))
                samples = [jsonsafe_row(dict(r)) for r in cursor.fetchall()]
            except sqlite3.Error:
                samples = []

            out[table_name] = {
                "columns": columns,
                "foreign_keys": foreign_keys,
                "row_count": row_count,
                "sample_rows": samples,
            }
    return out


def execute_and_parse_query(db_filepath, sql_query, timeout=QUERY_TIMEOUT_SECONDS, cancel_event=None):
    """Execute a read-only SQL query and return (rows, truncated).

    Strips trailing semicolons, opens a readonly connection, fetches up to
    MAX_RESULT_ROWS rows. `truncated` is True when the query matched more
    rows than the cap — callers must surface this to the user (silent
    truncation misrepresents the evidence).

    Raises QueryInterrupted on timeout/cancel (see get_readonly_connection).
    """
    cleaned = sql_query.rstrip(';').strip()
    with get_readonly_connection(db_filepath, timeout=timeout, cancel_event=cancel_event) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(cleaned)
        results = cursor.fetchmany(MAX_RESULT_ROWS + 1)
        truncated = len(results) > MAX_RESULT_ROWS
        return [jsonsafe_row(dict(row)) for row in results[:MAX_RESULT_ROWS]], truncated


# --- Write-ahead log (WAL) evidence ---------------------------------------
# Phones (iOS sms.db, Android msgstore.db) and browsers keep their databases
# in WAL mode: the newest transactions live in a separate "<name>-wal" file
# until a checkpoint merges them. Upload the main file alone and those
# records are silently missing; open the pair read-write and SQLite merges
# the log INTO the copy (it changed after hashing). Opened read-only, SQLite
# reads the log in place and changes neither file.

WAL_MAGIC = (0x377F0682, 0x377F0683)
SQLITE_MAGIC = b'SQLite format 3\x00'


def sqlite_header_journal_mode(path):
    """'wal' or 'rollback' from the database header (bytes 18-19), None if
    the file is not an SQLite database. A WAL-mode header means recent
    records *may* be in a -wal file — it stays 2 after a checkpoint too."""
    with open(path, 'rb') as f:
        header = f.read(100)
    if len(header) < 100 or not header.startswith(SQLITE_MAGIC):
        return None
    return 'wal' if 2 in (header[18], header[19]) else 'rollback'


def wal_frame_count(path):
    """Number of frames in a -wal file, or None if it isn't one."""
    try:
        with open(path, 'rb') as f:
            header = f.read(32)
        if len(header) < 32 or int.from_bytes(header[:4], 'big') not in WAL_MAGIC:
            return None
        page_size = int.from_bytes(header[8:12], 'big') or 65536
        return (os.path.getsize(path) - 32) // (page_size + 24)
    except OSError:
        return None


INTEGRITY_MAX_ISSUES = 20


def check_database_integrity(db_filepath):
    """[] when PRAGMA integrity_check is clean, else the first problems it
    reports. Partially-corrupt evidence (carved, half-written, interrupted
    extraction) is still evidence: callers warn, they don't reject."""
    with get_readonly_connection(db_filepath) as conn:
        rows = conn.execute(f'PRAGMA integrity_check({INTEGRITY_MAX_ISSUES});').fetchall()
    if [r[0] for r in rows] == ['ok']:
        return []
    # One row can pack several newline-separated problems under a
    # "*** in database main ***" banner: one list item per problem.
    issues = [line.strip() for r in rows for line in str(r[0]).splitlines()
              if line.strip() and not line.startswith('***')]
    return issues[:INTEGRITY_MAX_ISSUES] or ['integrity check failed']


def calculate_file_hash(filepath):
    """
    Calculate SHA256 hash of file for evidence integrity verification.
    Uses chunked reading to handle large files efficiently.

    Returns:
        str: Hexadecimal SHA256 hash
    """
    sha256 = hashlib.sha256()
    with open(filepath, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            sha256.update(chunk)
    return sha256.hexdigest()


def validate_upload_file(file, max_size_bytes=MAX_UPLOAD_SIZE_BYTES):
    """
    Validate uploaded file meets security and forensic requirements.

    Args:
        file: Werkzeug FileStorage object
        max_size_bytes: Maximum allowed file size (default 1GB)

    Returns:
        tuple: (is_valid: bool, error_message: str or None, file_type: str)
    """
    # Check file extension
    allowed_extensions = {'.db', '.sqlite', '.sqlite3', '.sql', '.csv'}
    file_ext = os.path.splitext(file.filename)[1].lower()

    if file_ext not in allowed_extensions:
        return False, f'Invalid file type. Allowed: {", ".join(allowed_extensions)}', None

    # Check file size
    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    file.seek(0)

    if file_size > max_size_bytes:
        return False, f'File too large: {file_size / (1024*1024*1024):.2f}GB. Maximum is {max_size_bytes / (1024*1024*1024):.0f}GB.', None

    if file_size == 0:
        return False, 'File is empty.', None

    logger.info(f"File validation passed: {file.filename} ({file_size / (1024*1024):.2f}MB)")

    return True, None, file_ext


_CSV_INT_RE = re.compile(r'-?(?:0|[1-9]\d*)')
_INT64_MIN, _INT64_MAX = -(2 ** 63), 2 ** 63 - 1
CSV_INSERT_BATCH = 5000


def _is_lossless_int(s):
    """Digits that survive int() → str() unchanged: no leading zeros, no '+'."""
    return bool(_CSV_INT_RE.fullmatch(s)) and _INT64_MIN <= int(s) <= _INT64_MAX


def _is_lossless_float(s):
    """A finite float whose repr round-trips to the exact original text."""
    try:
        f = float(s)
    except ValueError:
        return False
    return math.isfinite(f) and repr(f) == s


def _open_csv(csv_filepath):
    # utf-8-sig strips a BOM; errors='replace' keeps non-UTF-8 exports
    # (Windows-1252 from Excel) loadable instead of failing the upload.
    return open(csv_filepath, encoding='utf-8-sig', errors='replace', newline='')


def _sanitize_csv_headers(header):
    """Make headers valid, unique identifiers: special chars → '_', blanks
    get a positional name, and collisions ("Order ID"/"Order-ID" both
    sanitize to "Order_ID") get a numeric suffix."""
    seen = {}
    out = []
    for i, raw in enumerate(header):
        col = re.sub(r'[^\w]', '_', raw.strip()) or f'column_{i + 1}'
        if col in seen:
            seen[col] += 1
            col = f'{col}_{seen[col]}'
        else:
            seen[col] = 1
        out.append(col)
    return out


def convert_csv_to_sqlite(csv_filepath, db_filepath):
    """
    Convert CSV file to SQLite database for querying — without altering values.

    Type inference is lossless by construction: a column becomes INTEGER only
    if every value round-trips through int() unchanged, REAL only if every
    value round-trips through float(), otherwise TEXT. So phone numbers,
    ZIP codes and IDs with leading zeros ("0612345678", "02134") stay exact
    TEXT, and 64-bit IDs are never squeezed through a float. (The previous
    pandas importer turned "0612345678" into 612345678.0 — altered evidence.)
    Empty fields become NULL. Two streaming passes: infer, then insert.

    Args:
        csv_filepath: Path to source CSV file
        db_filepath: Path to target SQLite database

    Returns:
        dict: Schema dictionary (table_name -> [columns])

    Raises:
        Exception: If conversion fails
    """
    table_name = 'csv_data'
    csv.field_size_limit(2 ** 31 - 1)  # forensic exports can carry huge cells
    try:
        # Pass 1: header + per-column type inference
        with _open_csv(csv_filepath) as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if not header:
                raise ValueError("CSV file has no header row")
            columns = _sanitize_csv_headers(header)
            n_cols = len(columns)
            can_int = [True] * n_cols
            can_float = [True] * n_cols
            row_count = 0
            for line_no, row in enumerate(reader, start=2):
                if not row:
                    continue  # blank line
                if len(row) > n_cols:
                    raise ValueError(f"CSV line {line_no} has {len(row)} fields; the header has {n_cols}")
                row_count += 1
                for i, value in enumerate(row):
                    if value == '':
                        continue
                    if can_int[i] and not _is_lossless_int(value):
                        can_int[i] = False
                    # A REAL column must not hold integer-looking text either:
                    # "5" stored as REAL would read back as "5.0".
                    if can_float[i] and (_CSV_INT_RE.fullmatch(value) or not _is_lossless_float(value)):
                        can_float[i] = False

        types = ['INTEGER' if can_int[i] else 'REAL' if can_float[i] else 'TEXT'
                 for i in range(n_cols)]
        converters = [int if t == 'INTEGER' else float if t == 'REAL' else str for t in types]
        # A column that was entirely empty passes both checks — keep it TEXT.
        for i in range(n_cols):
            if can_int[i] and can_float[i]:
                types[i], converters[i] = 'TEXT', str

        # Pass 2: create table and insert, typed per column
        col_defs = ', '.join(f'"{c}" {t}' for c, t in zip(columns, types, strict=True))
        placeholders = ', '.join('?' * n_cols)
        conn = sqlite3.connect(db_filepath)
        try:
            conn.execute(f'DROP TABLE IF EXISTS "{table_name}"')
            conn.execute(f'CREATE TABLE "{table_name}" ({col_defs})')
            with _open_csv(csv_filepath) as f:
                reader = csv.reader(f)
                next(reader, None)  # header
                batch = []
                for row in reader:
                    if not row:
                        continue
                    row = row + [''] * (n_cols - len(row))  # pad short rows
                    batch.append([None if v == '' else converters[i](v) for i, v in enumerate(row)])
                    if len(batch) >= CSV_INSERT_BATCH:
                        conn.executemany(f'INSERT INTO "{table_name}" VALUES ({placeholders})', batch)
                        batch = []
                if batch:
                    conn.executemany(f'INSERT INTO "{table_name}" VALUES ({placeholders})', batch)
            conn.commit()
        finally:
            conn.close()

        logger.info(f"CSV converted to SQLite: {row_count} rows, {n_cols} columns "
                    f"({', '.join(f'{c}:{t}' for c, t in zip(columns, types, strict=True))})")
        return {table_name: columns}

    except Exception as e:
        logger.error(f"CSV conversion failed: {str(e)}")
        raise


def execute_sql_file(sql_filepath, db_filepath):
    """
    Execute SQL file to create database schema and load data.
    Supports CREATE TABLE, INSERT statements (blocks destructive commands).

    Args:
        sql_filepath: Path to .sql file
        db_filepath: Path to target SQLite database

    Returns:
        dict: Schema dictionary (table_name -> [columns])

    Raises:
        Exception: If SQL execution fails or contains forbidden commands
    """
    try:
        with open(sql_filepath, encoding='utf-8') as f:
            sql_content = f.read()

        # Security check: block destructive and dangerous operations.
        # Match whole words on string/comment-stripped SQL so identifiers like
        # a table named "attachments" or quoted data don't trip the check.
        sql_upper = strip_strings_and_comments(sql_content).upper()
        for keyword in FORBIDDEN_SQL_FILE_KEYWORDS:
            pattern = r'\b' + r'\s+'.join(re.escape(w) for w in keyword.split()) + r'\b'
            if re.search(pattern, sql_upper):
                raise ValueError(f"SQL file contains forbidden keyword: {keyword}")
        # Block trigger creation (triggers can execute arbitrary SQL on read)
        if re.search(r'\bCREATE\s+TRIGGER\b', sql_upper):
            raise ValueError("SQL file contains forbidden keyword: CREATE TRIGGER")

        # Execute SQL file. The keyword scan above gives readable errors; the
        # authorizer is the exact gate — SQLite reports every attach-like
        # operation (ATTACH, VACUUM INTO's internal attach) and trigger
        # creation to it, however the SQL is spelled.
        denied = []

        def _import_authorizer(action, arg1, arg2, db_name, trigger):
            if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
                denied.append('ATTACH / VACUUM INTO')
                return sqlite3.SQLITE_DENY
            if action in (sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_TRIGGER):
                denied.append('CREATE TRIGGER')
                return sqlite3.SQLITE_DENY
            if action == sqlite3.SQLITE_FUNCTION and (arg2 or '').lower() in _FORBIDDEN_FUNCTIONS:
                denied.append(arg2.upper())
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        conn = sqlite3.connect(db_filepath)
        try:
            conn.set_authorizer(_import_authorizer)
            cursor = conn.cursor()
            try:
                cursor.executescript(sql_content)
            except sqlite3.DatabaseError:
                if denied:
                    raise ValueError(f"SQL file contains forbidden operation: {denied[0]}") from None
                raise
            conn.set_authorizer(None)

            # Extract schema
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
            tables = cursor.fetchall()
            schema = {}
            for table_name in tables:
                table_name = table_name[0]
                cursor.execute(f'PRAGMA table_info("{table_name}");')
                columns = cursor.fetchall()
                schema[table_name] = [column[1] for column in columns]
            conn.commit()
        finally:
            conn.close()
        logger.info(f"SQL file executed: {len(schema)} tables created")

        return schema

    except Exception as e:
        logger.error(f"SQL file execution failed: {str(e)}")
        raise
