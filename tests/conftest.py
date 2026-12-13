"""Shared test fixtures."""

import pytest


@pytest.fixture(autouse=True)
def isolated_upload_folder(tmp_path, monkeypatch):
    """Route tests upload and delete files; they must never touch the user's
    real ~/.yourSQLfriend/uploads. (Before v3.18.0 an upload test named
    evidence.csv deleted the user's own uploads/evidence.db.)"""
    import yoursqlfriend.app as app_module
    uploads = tmp_path / 'isolated_uploads'
    uploads.mkdir()
    monkeypatch.setattr(app_module, 'UPLOAD_FOLDER', str(uploads))
    return uploads


@pytest.fixture(autouse=True)
def no_context_window_probe(monkeypatch):
    """The schema budget asks the provider for its context window; route tests
    must not make real HTTP calls to localhost:1234 (slow, flaky, and the
    result would depend on whatever model happens to be loaded)."""
    import yoursqlfriend.app as app_module
    monkeypatch.setattr(app_module, 'get_context_window', lambda *a, **k: None)


@pytest.fixture(autouse=True)
def isolated_session_store(tmp_path, monkeypatch):
    """Session snapshots go to a temp dir, never the user's real data dir."""
    import yoursqlfriend.app as app_module
    from yoursqlfriend.sessions import SharedSessionInterface
    sessions = tmp_path / 'isolated_sessions'
    monkeypatch.setattr(app_module.app, 'session_interface', SharedSessionInterface(str(sessions)))
    return sessions
