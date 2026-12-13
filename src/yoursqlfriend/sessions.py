"""Server-side sessions: one shared object per browser session, snapshotted to disk.

Replaces Flask-Session (filesystem backend). With it, every request loaded
its own copy of the session from disk and wrote the whole thing back when
done, so two overlapping requests (a chat stream and the 30-second status
poll, a query and its Stop) raced: the last one to finish silently wiped
the other's change. That is how v3.17.1's lost user messages happened, and
`SESSION_REFRESH_EACH_REQUEST = False` only narrowed the window.

Here every request of a browser session gets the *same* in-memory session
object: a change is visible to concurrent requests at once and is never
overwritten by a stale copy. Disk only holds a snapshot (written after a
request that changed something), so an open tab survives an app restart.

The cookie carries a random 256-bit id, signed with the app's secret key.
Also drops three dependencies (flask-session, cachelib, msgspec).
"""

import hashlib
import json
import logging
import os
import secrets
import threading
import time

from flask.sessions import SessionInterface, SessionMixin
from itsdangerous import BadSignature, Signer
from werkzeug.datastructures import CallbackDict

logger = logging.getLogger(__name__)

# Sessions unused this long are dropped from memory (their disk snapshot
# stays until "Clear stored data" removes week-old files).
SESSION_IDLE_SECONDS = 7 * 24 * 3600
_SID_BYTES = 32


class ServerSession(CallbackDict, SessionMixin):
    """A dict shared by every request of one browser session."""

    def __init__(self, sid, initial=None, new=False):
        def on_update(self_):
            self_.modified = True
        super().__init__(initial or {}, on_update)
        self.sid = sid
        self.new = new
        self.modified = False
        self.last_access = time.time()
        self.lock = threading.Lock()  # serialises disk snapshots


class SharedSessionInterface(SessionInterface):
    def __init__(self, directory):
        self.directory = directory
        os.makedirs(directory, exist_ok=True)
        self._sessions = {}
        self._lock = threading.Lock()
        self._last_prune = time.time()

    # --- cookie ---------------------------------------------------------
    def _signer(self, app):
        return Signer(app.secret_key, salt='yoursqlfriend-session')

    def _sid_from_cookie(self, app, request):
        raw = request.cookies.get(self.get_cookie_name(app))
        if not raw:
            return None
        try:
            return self._signer(app).unsign(raw).decode()
        except (BadSignature, UnicodeDecodeError):
            return None

    # --- storage --------------------------------------------------------
    def _path(self, sid):
        # The id itself never becomes a filename.
        return os.path.join(self.directory, hashlib.sha256(sid.encode()).hexdigest()[:32] + '.json')

    def _load(self, sid):
        try:
            with open(self._path(sid), encoding='utf-8') as f:
                data = json.load(f)
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _snapshot(self, sess):
        with sess.lock:
            for _ in range(3):
                try:
                    # dict() copies in one step; a nested list appended to by
                    # another request mid-dump is retried, never corrupted.
                    payload = json.dumps(dict(sess), default=str)
                    break
                except RuntimeError:
                    continue
            else:
                logger.warning("Session snapshot skipped: data kept changing")
                return
            path = self._path(sess.sid)
            tmp = f"{path}.{threading.get_ident()}.tmp"
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    f.write(payload)
                os.replace(tmp, path)
            except OSError as e:
                logger.warning(f"Session snapshot failed: {e}")
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def _prune(self, now):
        if now - self._last_prune < 3600:
            return
        self._last_prune = now
        stale = [sid for sid, s in self._sessions.items() if now - s.last_access > SESSION_IDLE_SECONDS]
        for sid in stale:
            del self._sessions[sid]

    # --- Flask hooks ----------------------------------------------------
    def open_session(self, app, request):
        sid = self._sid_from_cookie(app, request)
        now = time.time()
        with self._lock:
            self._prune(now)
            if sid:
                sess = self._sessions.get(sid)
                if sess is None:
                    data = self._load(sid)
                    if data is not None:  # survived an app restart
                        sess = self._sessions[sid] = ServerSession(sid, data)
                if sess is not None:
                    sess.last_access = now
                    return sess
        return ServerSession(secrets.token_urlsafe(_SID_BYTES), new=True)

    def save_session(self, app, session, response):
        if session.new:
            if not session:
                return  # nothing stored: no cookie, no session
            with self._lock:
                self._sessions.setdefault(session.sid, session)
            session.new = False
            response.set_cookie(
                self.get_cookie_name(app),
                self._signer(app).sign(session.sid).decode(),
                httponly=self.get_cookie_httponly(app),
                secure=self.get_cookie_secure(app),
                samesite=self.get_cookie_samesite(app),
                domain=self.get_cookie_domain(app),
                path=self.get_cookie_path(app),
            )
        if session.modified:
            session.modified = False
            self._snapshot(session)
