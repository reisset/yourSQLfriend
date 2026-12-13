"""Tier 5: shared server-side sessions (sessions.py)."""

import os
import threading

import pytest

import yoursqlfriend.app as app_module
from yoursqlfriend.app import app
from yoursqlfriend.sessions import SharedSessionInterface


@pytest.fixture
def client():
    app.config['TESTING'] = True
    with app.test_client() as c:
        yield c


@app.route('/_test/session_slow_append', methods=['POST'])
def _slow_append():  # test-only route: read-modify-write with a pause in between
    from flask import request, session
    history = session.get('chat_history', [])
    started.set()
    release.wait(5)
    history.append(request.json['msg'])
    session['chat_history'] = history
    return 'ok'


@app.route('/_test/session_set', methods=['POST'])
def _set():
    from flask import request, session
    session[request.json['key']] = request.json['value']
    return 'ok'


@app.route('/_test/session_get')
def _get():
    from flask import jsonify, session
    return jsonify(dict(session))


started, release = threading.Event(), threading.Event()


class TestSharedSessions:
    def test_overlapping_requests_keep_both_changes(self):
        """The v3.17.1 race: a slow request that loaded the session first
        used to write its stale copy back over a faster request's change.
        Two clients with the same cookie = two concurrent browser requests."""
        app.config['TESTING'] = True
        fast = app.test_client()
        resp = fast.post('/_test/session_set', json={'key': 'chat_history', 'value': []})
        cookie = resp.headers['Set-Cookie'].split(';')[0].split('=', 1)[1]
        slow = app.test_client()
        slow.set_cookie('session', cookie)
        started.clear()
        release.clear()
        worker = threading.Thread(target=lambda: slow.post('/_test/session_slow_append',
                                                           json={'msg': 'first'}))
        worker.start()
        assert started.wait(5)
        fast.post('/_test/session_set', json={'key': 'db_filepath', 'value': '/evidence.db'})
        release.set()
        worker.join(5)
        data = fast.get('/_test/session_get').get_json()
        assert data['chat_history'] == ['first'] and data['db_filepath'] == '/evidence.db'

    def test_survives_app_restart(self, client):
        client.post('/_test/session_set', json={'key': 'db_filepath', 'value': '/x.db'})
        directory = app.session_interface.directory
        app_module.app.session_interface = SharedSessionInterface(directory)  # "restart"
        assert client.get('/_test/session_get').get_json()['db_filepath'] == '/x.db'

    def test_tampered_cookie_gets_fresh_session(self, client):
        client.post('/_test/session_set', json={'key': 'db_filepath', 'value': '/x.db'})
        client.set_cookie('session', 'forged-session-id.signature')
        assert client.get('/_test/session_get').get_json() == {}

    def test_no_cookie_without_session_data(self, client):
        resp = client.get('/api/version')
        assert 'Set-Cookie' not in resp.headers

    def test_cookie_flags(self, client):
        resp = client.post('/_test/session_set', json={'key': 'a', 'value': 1})
        cookie = resp.headers['Set-Cookie']
        assert 'HttpOnly' in cookie and 'SameSite=Lax' in cookie

    def test_snapshot_never_named_after_session_id(self, client):
        client.post('/_test/session_set', json={'key': 'a', 'value': 1})
        directory = app.session_interface.directory
        sid = next(iter(app.session_interface._sessions))
        names = os.listdir(directory)
        assert names and all(sid not in n for n in names)
