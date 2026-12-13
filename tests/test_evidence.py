"""Tier 4: forensic evidence handling — write-ahead logs and partially
corrupt databases at upload."""

import gc
import hashlib
import io
import os
import shutil
import sqlite3
import tempfile

import pytest

from yoursqlfriend.app import app
from yoursqlfriend.database import (
    check_database_integrity, sqlite_header_journal_mode, wal_frame_count,
)


@pytest.fixture
def client():
    app.config['TESTING'] = True
    with app.test_client() as c:
        yield c


@pytest.fixture
def workdir():
    d = tempfile.mkdtemp()
    yield d
    gc.collect()
    shutil.rmtree(d, ignore_errors=True)


def _sha(path):
    return hashlib.sha256(open(path, 'rb').read()).hexdigest()


def make_wal_pair(workdir):
    """A WAL-mode database whose newest row exists only in its -wal file —
    the state of a phone database copied while the app was running."""
    src = os.path.join(workdir, 'live.db')
    conn = sqlite3.connect(src)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA wal_autocheckpoint=0')
    conn.execute('CREATE TABLE message (id INTEGER PRIMARY KEY, text TEXT)')
    conn.execute("INSERT INTO message VALUES (1, 'old')")
    conn.commit()
    conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    conn.execute("INSERT INTO message VALUES (2, 'only in the wal')")
    conn.commit()
    db, wal = os.path.join(workdir, 'sms.db'), os.path.join(workdir, 'sms.db-wal')
    shutil.copy(src, db)
    shutil.copy(src + '-wal', wal)
    conn.close()
    return db, wal


def make_corrupt_db(workdir):
    """Readable table, damaged index page: integrity_check complains."""
    path = os.path.join(workdir, 'damaged.db')
    conn = sqlite3.connect(path)
    conn.execute('PRAGMA page_size=1024')
    conn.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)')
    conn.execute('CREATE INDEX iv ON t(v)')
    conn.executemany('INSERT INTO t VALUES (?, ?)', [(i, f'value-{i:05d}') for i in range(2000)])
    conn.commit()
    root = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='iv'").fetchone()[0]
    conn.close()
    with open(path, 'r+b') as f:
        f.seek((root - 1) * 1024 + 200)
        f.write(b'\x00' * 300)
    return path


def upload(client, db_path, wal_path=None, name=None):
    data = {'database_file': (open(db_path, 'rb'), name or os.path.basename(db_path))}
    if wal_path:
        data['wal_file'] = (open(wal_path, 'rb'), os.path.basename(wal_path))
    try:
        return client.post('/upload', data=data, content_type='multipart/form-data')
    finally:
        for f, _ in data.values():
            f.close()


class TestHeaderHelpers:
    def test_journal_mode_from_header(self, workdir):
        db, wal = make_wal_pair(workdir)
        assert sqlite_header_journal_mode(db) == 'wal'
        plain = os.path.join(workdir, 'plain.db')
        sqlite3.connect(plain).execute('CREATE TABLE x (a)').connection.close()
        assert sqlite_header_journal_mode(plain) == 'rollback'
        not_db = os.path.join(workdir, 'notes.db')
        open(not_db, 'w').write('hello' * 40)
        assert sqlite_header_journal_mode(not_db) is None

    def test_wal_frame_count(self, workdir):
        db, wal = make_wal_pair(workdir)
        assert wal_frame_count(wal) >= 1
        assert wal_frame_count(db) is None

    def test_integrity_helper(self, workdir):
        assert check_database_integrity(make_corrupt_db(workdir))
        db, _ = make_wal_pair(workdir)
        assert check_database_integrity(db) == []


class TestWalUpload:
    def test_database_alone_warns_about_missing_log(self, client, workdir):
        db, _ = make_wal_pair(workdir)
        resp = upload(client, db)
        assert resp.status_code == 200
        meta = resp.get_json()['metadata']
        assert meta['journal_mode'] == 'wal' and meta['wal_missing'] is True
        rows = client.post('/execute_sql', json={'sql_query': 'SELECT text FROM message ORDER BY id'})
        assert [r['text'] for r in rows.get_json()['query_results']] == ['old']  # the loss we warn about

    def test_database_with_log_includes_newest_records(self, client, workdir):
        db, wal = make_wal_pair(workdir)
        resp = upload(client, db, wal)
        assert resp.status_code == 200
        meta = resp.get_json()['metadata']
        assert meta['wal_hash'] == _sha(wal) and meta['wal_frames'] >= 1
        assert 'wal_missing' not in meta
        assert meta['hash'] == _sha(db)  # the database's own hash, as before
        rows = client.post('/execute_sql', json={'sql_query': 'SELECT text FROM message ORDER BY id'})
        assert [r['text'] for r in rows.get_json()['query_results']] == ['old', 'only in the wal']

    def test_copies_are_never_modified(self, client, workdir):
        """Read-only throughout: the log is read in place, never merged into
        the copy (a read-write open checkpoints it and deletes the log)."""
        db, wal = make_wal_pair(workdir)
        upload(client, db, wal)
        client.post('/execute_sql', json={'sql_query': 'SELECT * FROM message'})
        with client.session_transaction() as sess:
            stored = sess['db_filepath']
        gc.collect()
        assert _sha(stored) == _sha(db)
        assert os.path.exists(stored + '-wal') and _sha(stored + '-wal') == _sha(wal)

    def test_with_and_without_log_get_separate_copies(self, client, workdir):
        db, wal = make_wal_pair(workdir)
        upload(client, db, wal)
        with client.session_transaction() as sess:
            with_log = sess['db_filepath']
        upload(client, db)
        with client.session_transaction() as sess:
            without_log = sess['db_filepath']
        assert with_log != without_log
        rows = client.post('/execute_sql', json={'sql_query': 'SELECT COUNT(*) AS n FROM message'})
        assert rows.get_json()['query_results'][0]['n'] == 1

    def test_garbage_log_rejected(self, client, workdir):
        db, _ = make_wal_pair(workdir)
        fake = os.path.join(workdir, 'sms.db-wal')
        open(fake, 'wb').write(b'not a wal file' * 10)
        resp = upload(client, db, fake)
        assert resp.status_code == 400 and 'write-ahead log' in resp.get_json()['error']

    def test_log_for_rollback_database_ignored(self, client, workdir):
        _, wal = make_wal_pair(workdir)
        plain = os.path.join(workdir, 'plain.db')
        conn = sqlite3.connect(plain)
        conn.execute('CREATE TABLE message (id INTEGER PRIMARY KEY, text TEXT)')
        conn.commit()
        conn.close()
        resp = upload(client, plain, wal)
        assert resp.status_code == 200 and resp.get_json()['metadata']['wal_ignored'] is True

    def test_second_file_must_be_a_wal(self, client, workdir):
        db, _ = make_wal_pair(workdir)
        resp = client.post('/upload', data={
            'database_file': (open(db, 'rb'), 'sms.db'),
            'wal_file': (io.BytesIO(b'x'), 'notes.txt'),
        }, content_type='multipart/form-data')
        assert resp.status_code == 400

    def test_export_records_the_log(self, client, workdir):
        db, wal = make_wal_pair(workdir)
        upload(client, db, wal)
        html = client.get('/export_chat').get_data(as_text=True)
        assert 'WAL SHA-256' in html and _sha(wal)[:16] in html

    def test_clear_stored_data_keeps_active_log(self, client, workdir):
        db, wal = make_wal_pair(workdir)
        upload(client, db, wal)
        with client.session_transaction() as sess:
            stored = sess['db_filepath']
        client.post('/clear_stored_data')
        assert os.path.exists(stored) and os.path.exists(stored + '-wal')


class TestCorruptEvidence:
    def test_partially_corrupt_database_loads_with_warning(self, client, workdir):
        resp = upload(client, make_corrupt_db(workdir))
        assert resp.status_code == 200
        issues = resp.get_json()['metadata']['integrity_issues']
        assert issues and isinstance(issues, list)
        rows = client.post('/execute_sql', json={'sql_query': 'SELECT COUNT(*) AS n FROM t'})
        assert rows.get_json()['query_results'][0]['n'] == 2000

    def test_export_records_integrity_problems(self, client, workdir):
        upload(client, make_corrupt_db(workdir))
        assert 'integrity_check reported' in client.get('/export_chat').get_data(as_text=True)

    def test_not_a_database_still_rejected(self, client, workdir):
        bogus = os.path.join(workdir, 'bogus.db')
        open(bogus, 'wb').write(b'\x00' * 4096)
        resp = upload(client, bogus)
        assert resp.status_code == 400 and 'not an SQLite database' in resp.get_json()['error']

    def test_clean_database_has_no_warnings(self, client, workdir):
        plain = os.path.join(workdir, 'plain.db')
        conn = sqlite3.connect(plain)
        conn.execute('CREATE TABLE a (x)')
        conn.commit()
        conn.close()
        meta = upload(client, plain).get_json()['metadata']
        assert meta['journal_mode'] == 'rollback'
        assert not {'integrity_issues', 'wal_missing', 'wal_hash'} & set(meta)
