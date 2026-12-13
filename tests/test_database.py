"""Direct tests for database.py: read-only guarantees, query execution,
file hashing, upload validation, and the .sql/.csv import paths."""

import gc
import hashlib
import io
import os
import sqlite3
import tempfile

import pytest
from werkzeug.datastructures import FileStorage

import json

from yoursqlfriend.database import (
    get_readonly_connection, execute_and_parse_query, calculate_file_hash,
    validate_upload_file, convert_csv_to_sqlite, execute_sql_file,
    build_rich_schema, jsonsafe_value,
    MAX_RESULT_ROWS,
)


@pytest.fixture
def blob_db():
    """DB with a BLOB column — real forensic databases (Skype, iOS) are full of them."""
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE contacts (id INTEGER PRIMARY KEY, name TEXT, avatar BLOB)')
    conn.execute("INSERT INTO contacts VALUES (1, 'Alice', ?)",
                 (b'\x89PNG\r\n\x1a\n' + b'\x00' * 100,))
    conn.execute("INSERT INTO contacts VALUES (2, 'Bob', NULL)")
    conn.commit()
    conn.close()  # explicit close — required for os.unlink on Windows
    yield path
    gc.collect()
    os.unlink(path)


@pytest.fixture
def temp_db():
    """Temporary SQLite DB with a small table."""
    fd, path = tempfile.mkstemp(suffix='.db')
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)')
    conn.execute("INSERT INTO items VALUES (1, 'alpha')")
    conn.execute("INSERT INTO items VALUES (2, 'beta')")
    conn.commit()
    conn.close()  # explicit close — required for os.unlink on Windows
    yield path
    gc.collect()  # release lingering read-only handles on Windows
    os.unlink(path)


@pytest.fixture
def temp_path():
    """A temp file path that is cleaned up afterwards (file may not exist)."""
    fd, path = tempfile.mkstemp()
    os.close(fd)
    yield path
    gc.collect()
    if os.path.exists(path):
        os.unlink(path)


# --- get_readonly_connection ---

class TestReadonlyConnection:
    def test_select_works(self, temp_db):
        with get_readonly_connection(temp_db) as conn:
            rows = conn.execute('SELECT * FROM items').fetchall()
            assert len(rows) == 2

    def test_write_rejected(self, temp_db):
        """The authorizer (plus mode=ro + query_only) must block all writes.
        The authorizer rejects at compile time with DatabaseError 'not authorized'."""
        with get_readonly_connection(temp_db) as conn:
            for stmt in ("INSERT INTO items VALUES (3, 'gamma')",
                         "UPDATE items SET label = 'x'",
                         "DROP TABLE items",
                         "PRAGMA query_only = OFF",
                         "ATTACH DATABASE ':memory:' AS other"):
                with pytest.raises(sqlite3.DatabaseError, match='not authorized'):
                    conn.execute(stmt)

    def test_write_rejected_without_authorizer(self, temp_db):
        """Defense in depth: mode=ro + query_only still block writes on their own."""
        with get_readonly_connection(temp_db) as conn:
            conn.set_authorizer(None)
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("INSERT INTO items VALUES (3, 'gamma')")

    def test_connection_closed_on_exit(self, temp_db):
        """The context manager must close the connection, not just end the txn."""
        with get_readonly_connection(temp_db) as conn:
            pass
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute('SELECT 1')


# --- BLOB safety (bytes crash jsonify; every JSON row path must sanitize) ---

class TestBlobSafety:
    def test_jsonsafe_value_renders_blob_placeholder(self):
        v = jsonsafe_value(b'\x89PNG\r\n\x1a\n' + b'\x00' * 100)
        assert v == '<BLOB 108 bytes, hex 89504e470d0a1a0a…>'  # file signature visible
        assert jsonsafe_value(b'') == '<BLOB 0 bytes>'
        assert jsonsafe_value(b'ab') == '<BLOB 2 bytes, hex 6162>'  # short: no ellipsis

    def test_jsonsafe_value_passes_other_types_through(self):
        for v in (None, 1, 1.5, 'text'):
            assert jsonsafe_value(v) is v

    def test_query_results_with_blob_are_json_serializable(self, blob_db):
        results, _ = execute_and_parse_query(blob_db, 'SELECT * FROM contacts ORDER BY id')
        json.dumps(results)  # must not raise
        assert results[0]['avatar'].startswith('<BLOB 108 bytes')
        assert results[1]['avatar'] is None

    def test_rich_schema_samples_with_blob_are_json_serializable(self, blob_db):
        rich = build_rich_schema(blob_db)
        json.dumps(rich)  # must not raise — this was the /upload 500
        assert rich['contacts']['sample_rows'][0]['avatar'].startswith('<BLOB')


# --- execute_and_parse_query ---

class TestExecuteAndParseQuery:
    def test_returns_list_of_dicts(self, temp_db):
        results, truncated = execute_and_parse_query(temp_db, 'SELECT * FROM items ORDER BY id')
        assert results == [
            {'id': 1, 'label': 'alpha'},
            {'id': 2, 'label': 'beta'},
        ]
        assert truncated is False

    def test_trailing_semicolon_stripped(self, temp_db):
        results, _ = execute_and_parse_query(temp_db, 'SELECT COUNT(*) AS n FROM items;')
        assert results[0]['n'] == 2

    def test_result_row_cap_sets_truncated_flag(self, temp_db):
        """Results are capped at MAX_RESULT_ROWS and the overflow is flagged —
        silent truncation would misrepresent the evidence."""
        conn = sqlite3.connect(temp_db)
        conn.executemany('INSERT INTO items (label) VALUES (?)',
                         [(f'row{i}',) for i in range(MAX_RESULT_ROWS + 50)])
        conn.commit()
        conn.close()
        results, truncated = execute_and_parse_query(temp_db, 'SELECT * FROM items')
        assert len(results) == MAX_RESULT_ROWS
        assert truncated is True

    def test_exact_cap_not_flagged_truncated(self, temp_db):
        """A result set of exactly MAX_RESULT_ROWS is complete, not truncated."""
        conn = sqlite3.connect(temp_db)
        conn.execute('DELETE FROM items')
        conn.executemany('INSERT INTO items (label) VALUES (?)',
                         [(f'row{i}',) for i in range(MAX_RESULT_ROWS)])
        conn.commit()
        conn.close()
        results, truncated = execute_and_parse_query(temp_db, 'SELECT * FROM items')
        assert len(results) == MAX_RESULT_ROWS
        assert truncated is False


# --- calculate_file_hash ---

class TestFileHash:
    def test_sha256_of_known_content(self, temp_path):
        with open(temp_path, 'wb') as f:
            f.write(b'forensic evidence')
        expected = hashlib.sha256(b'forensic evidence').hexdigest()
        assert calculate_file_hash(temp_path) == expected

    def test_hash_changes_with_content(self, temp_path):
        with open(temp_path, 'wb') as f:
            f.write(b'aaa')
        h1 = calculate_file_hash(temp_path)
        with open(temp_path, 'wb') as f:
            f.write(b'bbb')
        assert calculate_file_hash(temp_path) != h1


# --- validate_upload_file ---

def _storage(filename, content=b'data'):
    return FileStorage(stream=io.BytesIO(content), filename=filename)


class TestValidateUploadFile:
    def test_allowed_extension(self):
        ok, err, ext = validate_upload_file(_storage('evidence.db'))
        assert ok is True and err is None and ext == '.db'

    def test_rejected_extension(self):
        ok, err, ext = validate_upload_file(_storage('malware.exe'))
        assert ok is False and 'Invalid file type' in err

    def test_empty_file_rejected(self):
        ok, err, ext = validate_upload_file(_storage('empty.db', b''))
        assert ok is False and 'empty' in err.lower()

    def test_oversize_rejected(self):
        ok, err, ext = validate_upload_file(_storage('big.db', b'x' * 100), max_size_bytes=50)
        assert ok is False and 'too large' in err.lower()


# --- convert_csv_to_sqlite ---

class TestConvertCsv:
    def test_basic_conversion(self, temp_path):
        csv_path = temp_path + '.csv'
        db_path = temp_path + '.converted.db'
        try:
            with open(csv_path, 'w', encoding='utf-8') as f:
                f.write('id,full name,city\n1,Alice A,Paris\n2,Bob B,Lyon\n')
            schema = convert_csv_to_sqlite(csv_path, db_path)
            # Column names sanitized (space -> underscore)
            assert schema == {'csv_data': ['id', 'full_name', 'city']}
            rows, _ = execute_and_parse_query(db_path, 'SELECT * FROM csv_data ORDER BY id')
            assert len(rows) == 2 and rows[0]['full_name'] == 'Alice A'
        finally:
            gc.collect()
            for p in (csv_path, db_path):
                if os.path.exists(p):
                    os.unlink(p)

    def test_colliding_headers_deduplicated(self, temp_path):
        """'Order ID' and 'Order-ID' both sanitize to Order_ID — the second
        must get a numeric suffix instead of failing the whole upload."""
        csv_path = temp_path + '.csv'
        db_path = temp_path + '.converted.db'
        try:
            with open(csv_path, 'w', encoding='utf-8') as f:
                f.write('Order ID,Order-ID,Order.ID\n1,2,3\n')
            schema = convert_csv_to_sqlite(csv_path, db_path)
            assert schema == {'csv_data': ['Order_ID', 'Order_ID_2', 'Order_ID_3']}
        finally:
            gc.collect()
            for p in (csv_path, db_path):
                if os.path.exists(p):
                    os.unlink(p)


# --- execute_sql_file (security-relevant import gate) ---

class TestExecuteSqlFile:
    def _run(self, sql_content, temp_path):
        sql_path = temp_path + '.sql'
        db_path = temp_path + '.created.db'
        with open(sql_path, 'w', encoding='utf-8') as f:
            f.write(sql_content)
        try:
            return execute_sql_file(sql_path, db_path)
        finally:
            gc.collect()
            for p in (sql_path, db_path):
                if os.path.exists(p):
                    os.unlink(p)

    def test_create_and_insert_allowed(self, temp_path):
        schema = self._run(
            'CREATE TABLE logs (id INTEGER, msg TEXT);\n'
            "INSERT INTO logs VALUES (1, 'hello');\n",
            temp_path,
        )
        assert schema == {'logs': ['id', 'msg']}

    def test_attach_rejected(self, temp_path):
        with pytest.raises(ValueError, match='forbidden'):
            self._run("ATTACH DATABASE '/tmp/other.db' AS other;", temp_path)

    def test_load_extension_rejected(self, temp_path):
        with pytest.raises(ValueError, match='forbidden'):
            self._run("SELECT load_extension('evil.so');", temp_path)

    def test_create_trigger_rejected(self, temp_path):
        with pytest.raises(ValueError, match='forbidden'):
            self._run(
                'CREATE TABLE t (id INT);\n'
                'CREATE TRIGGER tr AFTER INSERT ON t BEGIN SELECT 1; END;',
                temp_path,
            )

    def test_create_trigger_rejected_case_insensitive(self, temp_path):
        with pytest.raises(ValueError, match='forbidden'):
            self._run('create   trigger tr AFTER INSERT ON t BEGIN SELECT 1; END;', temp_path)

    def test_identifier_containing_keyword_allowed(self, temp_path):
        """A table named 'attachments' must not trip the ATTACH blocklist —
        the keyword check is word-boundary, not substring."""
        schema = self._run(
            'CREATE TABLE attachments (id INTEGER, path TEXT);\n'
            "INSERT INTO attachments VALUES (1, 'photo.jpg');",
            temp_path,
        )
        assert schema == {'attachments': ['id', 'path']}

    def test_keyword_inside_string_literal_allowed(self, temp_path):
        """Keywords inside data values are content, not commands."""
        schema = self._run(
            'CREATE TABLE notes (msg TEXT);\n'
            "INSERT INTO notes VALUES ('please ATTACH the report');",
            temp_path,
        )
        assert schema == {'notes': ['msg']}


# --- v3.18.0: query hardening (DQS, authorizer, timeout/cancel) -------------

import subprocess  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402

from yoursqlfriend import database as database_module  # noqa: E402
from yoursqlfriend.database import QueryInterrupted  # noqa: E402

# Recursive CTE that runs ~forever: a stand-in for a runaway cross join.
_RUNAWAY_SQL = ("WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) "
                "SELECT COUNT(*) FROM r")


class TestDoubleQuotedStringLiterals:
    """SQLite's DQS quirk turned a misspelled "column" into the string
    'column': no error, plausible wrong results, and auto-correction never
    fired. It must now fail loudly with "no such column"."""

    def test_misspelled_quoted_column_raises(self, temp_db):
        for sql in ('SELECT "lable" FROM items',
                    "SELECT COUNT(*) FROM items WHERE \"lable\" = 'alpha'",
                    'SELECT * FROM items ORDER BY "lable"'):
            with pytest.raises(sqlite3.OperationalError, match='no such column'):
                execute_and_parse_query(temp_db, sql)

    def test_correct_quoted_column_still_works(self, temp_db):
        rows, _ = execute_and_parse_query(temp_db, 'SELECT "label" FROM items ORDER BY "id"')
        assert [r['label'] for r in rows] == ['alpha', 'beta']

    def test_single_quoted_strings_unaffected(self, temp_db):
        rows, _ = execute_and_parse_query(temp_db, "SELECT id FROM items WHERE label = 'beta'")
        assert rows == [{'id': 2}]


class TestReadonlyAuthorizer:
    @pytest.mark.parametrize('sql', [
        "SELECT replace(label, 'a', 'o') AS x FROM items",
        "SELECT id, ROW_NUMBER() OVER (ORDER BY id DESC) AS rn FROM items",
        "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 3) SELECT n FROM r",
        "SELECT name FROM sqlite_master",
        "SELECT name FROM pragma_table_info('items')",
        'PRAGMA table_info("items")',
        "PRAGMA foreign_key_list(items)",
        "PRAGMA user_version",
    ])
    def test_read_only_sql_allowed(self, temp_db, sql):
        execute_and_parse_query(temp_db, sql)  # must not raise

    @pytest.mark.parametrize('sql', [
        "PRAGMA user_version = 5",
        "PRAGMA journal_mode = DELETE",
        "SELECT load_extension('evil')",
    ])
    def test_writes_and_dangerous_calls_denied(self, temp_db, sql):
        with pytest.raises(sqlite3.DatabaseError) as exc:
            execute_and_parse_query(temp_db, sql)
        assert database_module.is_authorizer_denial(exc.value)


class TestQueryTimeoutAndCancel:
    def test_runaway_query_times_out(self, temp_db):
        with pytest.raises(QueryInterrupted) as exc:
            execute_and_parse_query(temp_db, _RUNAWAY_SQL, timeout=0.2)
        assert exc.value.reason == 'timeout'
        assert 'timed out' in str(exc.value)

    def test_cancel_event_stops_query(self, temp_db):
        cancel = threading.Event()
        threading.Timer(0.2, cancel.set).start()
        with pytest.raises(QueryInterrupted) as exc:
            execute_and_parse_query(temp_db, _RUNAWAY_SQL, timeout=30, cancel_event=cancel)
        assert exc.value.reason == 'cancelled'

    def test_interrupt_is_not_a_sqlite_error(self):
        """The correction loop catches sqlite3.Error — an interrupt must not
        be mistaken for a SQL mistake and sent to the LLM."""
        assert not issubclass(QueryInterrupted, sqlite3.Error)

    def test_normal_query_unaffected_by_timeout(self, temp_db):
        rows, _ = execute_and_parse_query(temp_db, 'SELECT * FROM items', timeout=5)
        assert len(rows) == 2


# --- v3.18.0: lossless CSV import (no pandas) -------------------------------

def _csv_to_db(temp_path, content, encoding='utf-8'):
    csv_path = temp_path + '.csv'
    db_path = temp_path + '.converted.db'
    with open(csv_path, 'w', encoding=encoding, newline='') as f:
        f.write(content)
    schema = convert_csv_to_sqlite(csv_path, db_path)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute('SELECT * FROM csv_data').fetchall()
        types = {r[1]: r[2] for r in conn.execute('PRAGMA table_info(csv_data)')}
    finally:
        conn.close()
    os.unlink(csv_path)
    gc.collect()
    os.unlink(db_path)
    return schema, rows, types


class TestLosslessCsvImport:
    def test_leading_zeros_and_big_ids_preserved(self, temp_path):
        """The pandas importer turned 0612345678 into 612345678.0 — altered evidence."""
        _, rows, types = _csv_to_db(
            temp_path,
            'phone,account_id,zip,amount,note\n'
            '0612345678,123456789012345678,02134,12.5,a\n'
            ',123456789012345679,,0.1,b\n')
        assert rows[0] == ('0612345678', 123456789012345678, '02134', 12.5, 'a')
        assert rows[1] == (None, 123456789012345679, None, 0.1, 'b')
        assert types == {'phone': 'TEXT', 'account_id': 'INTEGER', 'zip': 'TEXT',
                         'amount': 'REAL', 'note': 'TEXT'}

    def test_non_roundtrip_numbers_stay_text(self, temp_path):
        """'1.50', '1e5', '+7' and int/float mixes cannot be stored as numbers
        without changing how they read back — keep the exact text."""
        _, rows, types = _csv_to_db(temp_path, 'a,b,c,d\n1.50,1e5,+7,5\n2,2,8,5.5\n')
        assert rows[0] == ('1.50', '1e5', '+7', '5')
        assert set(types.values()) == {'TEXT'}

    def test_int64_overflow_stays_text(self, temp_path):
        _, rows, types = _csv_to_db(temp_path, 'id\n99999999999999999999\n')
        assert rows == [('99999999999999999999',)] and types['id'] == 'TEXT'

    def test_bom_blank_header_and_short_rows(self, temp_path):
        schema, rows, _ = _csv_to_db(temp_path, 'name,,city\nAlice,x\n', encoding='utf-8-sig')
        assert schema == {'csv_data': ['name', 'column_2', 'city']}
        assert rows == [('Alice', 'x', None)]

    def test_quoted_fields_with_commas_and_newlines(self, temp_path):
        _, rows, _ = _csv_to_db(temp_path, 'id,msg\n1,"hello, world\nline two"\n')
        assert rows == [(1, 'hello, world\nline two')]

    def test_row_longer_than_header_rejected(self, temp_path):
        csv_path = temp_path + '.csv'
        with open(csv_path, 'w', encoding='utf-8') as f:
            f.write('a,b\n1,2,3\n')
        try:
            with pytest.raises(ValueError, match='line 2'):
                convert_csv_to_sqlite(csv_path, temp_path + '.converted.db')
        finally:
            gc.collect()
            for p in (csv_path, temp_path + '.converted.db'):
                if os.path.exists(p):
                    os.unlink(p)

    def test_pandas_no_longer_imported(self):
        out = subprocess.run(
            [sys.executable, '-c',
             'import sys, yoursqlfriend.app; print("pandas" in sys.modules)'],
            capture_output=True, text=True, check=True)
        assert out.stdout.strip().splitlines()[-1] == 'False'


# --- v3.18.0: .sql import cannot write outside the uploads folder ------------

class TestSqlImportFileWrites:
    def _sql_file(self, temp_path, body):
        sql_path = temp_path + '.sql'
        with open(sql_path, 'w', encoding='utf-8') as f:
            f.write(body)
        return sql_path

    def _cleanup(self, *paths):
        gc.collect()
        for p in paths:
            if os.path.exists(p):
                os.unlink(p)

    def test_vacuum_into_rejected(self, temp_path):
        target = (temp_path + '.escaped.db').replace('\\', '/')
        sql_path = self._sql_file(temp_path, f"CREATE TABLE a(x); VACUUM INTO '{target}';")
        db_path = temp_path + '.imported.db'
        try:
            with pytest.raises(ValueError, match='VACUUM'):
                execute_sql_file(sql_path, db_path)
            assert not os.path.exists(target)
        finally:
            self._cleanup(sql_path, db_path, target)

    def test_authorizer_blocks_vacuum_into_without_keyword_scan(self, temp_path, monkeypatch):
        """Even if the keyword scan misses a spelling, SQLite's authorizer
        sees VACUUM INTO's internal attach and refuses it."""
        monkeypatch.setattr(database_module, 'FORBIDDEN_SQL_FILE_KEYWORDS', [])
        target = (temp_path + '.escaped2.db').replace('\\', '/')
        sql_path = self._sql_file(temp_path, f"CREATE TABLE a(x); VACUUM INTO '{target}';")
        db_path = temp_path + '.imported2.db'
        try:
            with pytest.raises(ValueError, match='ATTACH / VACUUM INTO'):
                execute_sql_file(sql_path, db_path)
            assert not os.path.exists(target)
        finally:
            self._cleanup(sql_path, db_path, target)

    def test_normal_dump_still_imports(self, temp_path):
        sql_path = self._sql_file(temp_path, (
            "PRAGMA foreign_keys=OFF;\nBEGIN TRANSACTION;\n"
            "CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT);\n"
            "INSERT INTO t VALUES (1, 'replace me');\nCOMMIT;\n"))
        db_path = temp_path + '.imported3.db'
        try:
            assert execute_sql_file(sql_path, db_path) == {'t': ['id', 'name']}
        finally:
            self._cleanup(sql_path, db_path)


class TestBigIntegerJsonSafety:
    """64-bit IDs beyond 2^53 are rounded by JavaScript's JSON.parse — two
    distinct evidence IDs rendered identically. They travel as strings."""

    def test_large_ints_become_exact_strings(self):
        assert jsonsafe_value(123456789012345678) == '123456789012345678'
        assert jsonsafe_value(-(2 ** 63)) == str(-(2 ** 63))

    def test_safe_range_and_other_types_untouched(self):
        assert jsonsafe_value(2 ** 53 - 1) == 2 ** 53 - 1
        assert jsonsafe_value(13_300_000_000) == 13_300_000_000
        assert jsonsafe_value(True) is True
        assert jsonsafe_value(1.5) == 1.5

    def test_string_id_still_matches_integer_column(self, temp_path):
        """Row Inspector sends the string back; INTEGER affinity must match it."""
        db_path = temp_path + '.ids.db'
        conn = sqlite3.connect(db_path)
        conn.execute('CREATE TABLE calls (call_id INTEGER, note TEXT)')
        conn.executemany('INSERT INTO calls VALUES (?, ?)',
                         [(123456789012345678, 'a'), (123456789012345679, 'b')])
        conn.commit()
        conn.close()
        try:
            rows, _ = execute_and_parse_query(db_path, 'SELECT call_id FROM calls ORDER BY note')
            assert [r['call_id'] for r in rows] == ['123456789012345678', '123456789012345679']
            with get_readonly_connection(db_path) as c:
                hit = c.execute('SELECT note FROM calls WHERE call_id = ?', ('123456789012345679',)).fetchall()
            assert hit == [('b',)]
        finally:
            gc.collect()
            os.unlink(db_path)
