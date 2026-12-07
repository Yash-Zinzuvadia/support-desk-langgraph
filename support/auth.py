"""Argon2id passwords and expiring, opaque database-backed sessions."""

import hashlib
import secrets
import time
from functools import lru_cache

from pwdlib import PasswordHash

from .storage import Actor, SupportStore

SESSION_COOKIE = 'support_session'
SESSION_SECONDS = 8 * 60 * 60
PASSWORD_HASH = PasswordHash.recommended()


@lru_cache(maxsize=1)
def dummy_hash():
    """Give unknown usernames a password verification path with comparable work."""
    return PASSWORD_HASH.hash(secrets.token_urlsafe(32))


def token_hash(token: str | None) -> str | None:
    """Validate the expected cookie shape and hash the opaque session token."""
    if not token or len(token) != 43 or not token.isascii():
        return None
    return hashlib.sha256(token.encode('ascii')).hexdigest()


class Auth:
    """Verify passwords and manage expiring server-side sessions."""

    def __init__(self, store: SupportStore):
        """Use the initialized store and prepare the dummy password hash."""
        self.store = store
        dummy_hash()

    def login(self, username: str, password: str) -> tuple[Actor, str] | None:
        """Verify credentials and create an expiring session on success."""
        with self.store.connect() as db:
            row = db.execute(
                'SELECT id AS user_id, username, tenant_id, role, password_hash FROM users WHERE username = ?',
                (username.strip().lower(),),
            ).fetchone()
        known_hash = row['password_hash'] if row else dummy_hash()
        if not PASSWORD_HASH.verify(password, known_hash) or row is None:
            return None

        actor = Actor(row['user_id'], row['tenant_id'], row['username'], row['role'])
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with self.store.connect() as db:
            db.execute('DELETE FROM sessions WHERE expires_at <= ?', (now,))
            db.execute('INSERT INTO sessions VALUES (?, ?, ?)', (token_hash(token), actor.user_id, now + SESSION_SECONDS))
        return actor, token

    def authenticate(self, token: str | None) -> Actor | None:
        """Resolve a current actor by looking up an unexpired session."""
        digest = token_hash(token)
        if digest is None:
            return None
        with self.store.connect() as db:
            row = db.execute(
                """SELECT u.id AS user_id, u.username, u.tenant_id, u.role FROM sessions s
                JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ?""",
                (digest, int(time.time())),
            ).fetchone()
        return Actor(**dict(row)) if row else None

    def logout(self, token: str | None):
        """Revoke a cookie's token if it has a stored session."""
        digest = token_hash(token)
        if digest:
            with self.store.connect() as db:
                db.execute('DELETE FROM sessions WHERE token_hash = ?', (digest,))
