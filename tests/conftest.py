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
