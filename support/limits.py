"""Bound login attempts and provider-producing work before it enters the queue."""

import hashlib
import math
import os
import time
from dataclasses import dataclass


class RateLimited(ValueError):
    """Return a safe 429 reason and a minimum delay before retrying."""

    def __init__(self, message: str, seconds: float):
        """Round the retry hint up for the HTTP Retry-After header."""
        self.retry_after = max(1, math.ceil(seconds))
        super().__init__(message)


@dataclass(frozen=True)
class Limits:
    """Set local host limits independently of the graph's context budgets."""

    login_per_minute: int = 20
    runs_per_minute: int = 20
    active_per_actor: int = 3
    active_per_tenant: int = 12

    def __post_init__(self):
        """Reject unavailable or unbounded local capacity settings."""
        if any(not 1 <= value <= 1_000 for value in vars(self).values()):
            raise ValueError('Set each admission limit to an integer from 1 to 1000.')

    @classmethod
    def from_env(cls):
        """Read operator overrides at startup and fail visibly on invalid settings."""
        return cls(
            int(os.getenv('SUPPORT_LOGIN_PER_MINUTE', '20')),
            int(os.getenv('SUPPORT_RUNS_PER_MINUTE', '20')),
            int(os.getenv('SUPPORT_ACTIVE_PER_ACTOR', '3')),
            int(os.getenv('SUPPORT_ACTIVE_PER_TENANT', '12')),
        )

    def login(self, store, client_host: str):
        """Charge an attempt before the password check without storing the raw address."""
        bucket = hashlib.sha256(client_host.encode()).hexdigest()
        now = int(time.time())
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM login_windows WHERE started_at<=?', (now - 60,))
            row = db.execute('SELECT started_at,hits FROM login_windows WHERE bucket=?', (bucket,)).fetchone()
            if row and row['hits'] >= self.login_per_minute:
                raise RateLimited('Too many sign-in attempts. Try again shortly.', row['started_at'] + 60 - now)
            db.execute("""INSERT INTO login_windows VALUES (?,?,1)
                          ON CONFLICT(bucket) DO UPDATE SET hits=hits+1""", (bucket, now))

    def check_run(self, db, actor, now: float):
        """Check limits in the same write transaction that accepts the job."""
        recent = db.execute('SELECT count(*),min(created_at) FROM runs WHERE actor_id=? AND created_at>?',
                            (actor.user_id, now - 60)).fetchone()
        if recent[0] >= self.runs_per_minute:
            raise RateLimited('Too many requests. Try again shortly.', recent[1] + 60 - now)
        active_by_actor = db.execute("""SELECT count(*) FROM runs WHERE actor_id=?
                                        AND status IN ('queued','running','retry_wait')""", (actor.user_id,)).fetchone()[0]
        if active_by_actor >= self.active_per_actor:
            raise RateLimited('Your active requests reached the limit.', 1)
        active_by_tenant = db.execute("""SELECT count(*) FROM runs r JOIN cases c USING(thread_id)
                                         WHERE c.tenant_id=? AND r.status IN ('queued','running','retry_wait')""",
                                      (actor.tenant_id,)).fetchone()[0]
        if active_by_tenant >= self.active_per_tenant:
            raise RateLimited('This support queue is at capacity. Try again shortly.', 1)
