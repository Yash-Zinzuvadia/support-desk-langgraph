"""Persist run submission, claims, retries, cancellation, and scoped job views."""

import json
import time
from uuid import uuid4

from .limits import Limits
from .service import CaseStateConflict
from .storage import Actor, CaseForbidden, CaseNotFound, SupportStore

ACTIVE = frozenset({'queued', 'running', 'retry_wait'})
TERMINAL = frozenset({'completed', 'failed', 'cancelled', 'expired'})
SCOPE_SQL = "c.tenant_id = ? AND (? != 'customer' OR c.customer_id = ?)"


def public_run(row) -> dict:
    """Give clients job status and timing without exposing the stored payload."""
    return {
        'run_id': row['id'], 'thread_id': row['thread_id'], 'status': row['status'],
        'operation': row['operation'], 'attempts': row['attempts'], 'max_attempts': row['max_attempts'],
        'reason': row['reason'], 'cancel_requested': bool(row['cancel_requested']),
        'queue_wait_ms': round(1000 * (row['first_started_at'] - row['created_at']), 1)
        if row['first_started_at'] is not None else None,
        'deadline_at': row['deadline_at'], 'finished_at': row['finished_at'],
        'retry_at': row['available_at'] if row['status'] == 'retry_wait' else None,
    }


class RunQueue:
    """Keep SQLite transactions short and make the run row the dispatch record."""

    def __init__(self, store: SupportStore, *, deadline_seconds=120, max_attempts=3, limits=None):
        """Configure the attempt and wall-clock budgets copied into each new run."""
        if not 1 <= deadline_seconds <= 3600 or not 1 <= max_attempts <= 10:
            raise ValueError('Use a run deadline of 1–3600 seconds and 1–10 attempts.')
        self.store = store
        self.deadline_seconds = deadline_seconds
        self.max_attempts = max_attempts
        self.limits = limits or Limits()

    def submit(self, actor: Actor, thread_id: str, operation: str, payload: dict,
               request_id: str, *, previous_id: str | None = None) -> dict:
        """Commit a new case and run together, or add a run to a paused case."""
        run_id = str(uuid4())
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            identity = db.execute('SELECT tenant_id,role FROM users WHERE id=?', (actor.user_id,)).fetchone()
            if identity is None or tuple(identity) != (actor.tenant_id, actor.role):
                raise CaseForbidden('Your account access changed. Sign in again.')
            if operation == 'start':
                if actor.role != 'customer':
                    raise CaseForbidden('Only customers can open a case.')
            else:
                scoped = db.execute('SELECT 1 FROM cases c WHERE c.thread_id=? AND ' + SCOPE_SQL,
                                    (thread_id, actor.tenant_id, actor.role, actor.user_id)).fetchone()
                if scoped is None:
                    raise CaseNotFound('Case not found.')
                previous = db.execute('SELECT id, status FROM runs WHERE thread_id=? ORDER BY seq DESC LIMIT 1',
                                      (thread_id,)).fetchone()
                if previous and previous['status'] in ACTIVE:
                    raise CaseStateConflict('This case already has an active run.')
                if (previous['id'] if previous else None) != previous_id:
                    raise CaseStateConflict('This case changed. Reload it and try again.')
                if previous and previous['status'] != 'completed':
                    raise CaseStateConflict('This case ended after a failed, cancelled, or expired run.')
            self.limits.check_run(db, actor, now)
            if operation == 'start':
                db.execute('INSERT INTO cases (thread_id, tenant_id, customer_id) VALUES (?, ?, ?)',
                           (thread_id, actor.tenant_id, actor.user_id))
            db.execute(
                """INSERT INTO runs (id,thread_id,actor_id,operation,payload,request_id,status,
                    max_attempts,created_at,available_at,deadline_at)
                    VALUES (?,?,?,?,?,?,'queued',?,?,?,?)""",
                (run_id, thread_id, actor.user_id, operation, json.dumps(payload), request_id,
                 self.max_attempts, now, now, now + self.deadline_seconds),
            )
            row = db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
        return public_run(row)

    def latest(self, thread_id: str):
        """Read the latest run after the caller has checked case access."""
        with self.store.connect() as db:
            return db.execute('SELECT * FROM runs WHERE thread_id=? ORDER BY seq DESC LIMIT 1',
                              (thread_id,)).fetchone()

    def get(self, actor: Actor, run_id: str) -> dict:
        """Return a job only to its customer or same-tenant staff."""
        with self.store.connect() as db:
            row = self._visible(db, actor, run_id)
        return public_run(row)

    def events(self, actor: Actor, run_id: str, after: int = 0) -> tuple:
        """Read the visible run and its undelivered event snapshots together."""
        with self.store.connect() as db:
            db.execute('BEGIN')
            row = self._visible(db, actor, run_id)
            latest = db.execute('SELECT max(sequence) FROM run_events WHERE run_id=?', (run_id,)).fetchone()[0] or 0
            events = db.execute("""SELECT sequence,status,attempts,reason,cancel_requested,queue_wait_ms,at
                                   FROM run_events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT 32""",
                                (run_id, after)).fetchall()
        return row, latest, [dict(event) for event in events]

    @staticmethod
    def _visible(db, actor: Actor, run_id: str):
        """Apply the same ownership rule to run status and cancellation."""
        row = db.execute('SELECT r.* FROM runs r JOIN cases c USING(thread_id) WHERE r.id=? AND ' + SCOPE_SQL,
                         (run_id, actor.tenant_id, actor.role, actor.user_id)).fetchone()
        if row is None:
            raise CaseNotFound('Run not found.')
        return row

    def cancel(self, actor: Actor, run_id: str) -> dict:
        """Cancel waiting work immediately or flag running work for its next safe stop."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = self._visible(db, actor, run_id)
            if actor.role not in {'customer', 'supervisor'}:
                raise CaseForbidden('Only the customer or a supervisor can cancel this run.')
            if row['status'] in TERMINAL:
                return public_run(row)
            if row['status'] == 'running':
                db.execute('UPDATE runs SET cancel_requested=1 WHERE id=?', (run_id,))
            else:
                db.execute("""UPDATE runs SET status='cancelled', cancel_requested=1,
                            reason='cancel_requested', finished_at=? WHERE id=?""", (time.time(), run_id))
            return public_run(db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone())

    def claim(self):
        """Claim one due job under a write lock after expiring overdue queued jobs."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            db.execute("""UPDATE runs SET status='expired', reason='deadline', finished_at=?
                       WHERE status IN ('queued','retry_wait') AND deadline_at<=?""", (now, now))
            return db.execute(
                """UPDATE runs SET status='running', attempts=attempts+1, reason=NULL,
                    first_started_at=COALESCE(first_started_at, ?)
                    WHERE seq=(SELECT seq FROM runs WHERE status IN ('queued','retry_wait')
                               AND available_at<=? AND deadline_at>? ORDER BY available_at, seq LIMIT 1)
                    RETURNING *""", (now, now, now),
            ).fetchone()

    def claimed(self) -> list:
        """List claims left by the previous holder of the worker lock."""
        with self.store.connect() as db:
            return db.execute("SELECT * FROM runs WHERE status='running' ORDER BY seq").fetchall()

    def stop_reason(self, run_id: str) -> str | None:
        """Check for deadline or cancellation at a graph boundary."""
        with self.store.connect() as db:
            row = db.execute('SELECT cancel_requested,deadline_at FROM runs WHERE id=?', (run_id,)).fetchone()
        return self._stop_reason(row, time.time())

    @staticmethod
    def _stop_reason(row, now: float) -> str | None:
        """Give persisted cancellation priority over elapsed time."""
        if row['cancel_requested']:
            return 'cancel_requested'
        return 'deadline' if now >= row['deadline_at'] else None

    def finish(self, run_id: str, status: str, reason: str | None = None, *, delay=0):
        """Finish or requeue a claim, resolving any race with cancellation."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM runs WHERE id=? AND status='running'", (run_id,)).fetchone()
            if row is None:
                raise RuntimeError('The run is no longer claimed.')
            now = time.time()
            if stopped := self._stop_reason(row, now):
                status, reason = ('cancelled' if stopped == 'cancel_requested' else 'expired'), stopped
            elif status == 'retry_wait':
                if row['attempts'] >= row['max_attempts']:
                    status, reason = 'failed', 'retry_limit'
                elif now + delay >= row['deadline_at']:
                    status, reason = 'expired', 'retry_deadline'
            db.execute('UPDATE runs SET status=?,reason=?,available_at=?,finished_at=? WHERE id=?',
                       (status, reason, now + delay, now if status in TERMINAL else None, run_id))
            return db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()

    def metrics(self, actor: Actor) -> dict:
        """Aggregate queue status and oldest waiting run for one staff tenant."""
        if actor.role == 'customer':
            raise CaseForbidden('Queue monitoring is for staff.')
        with self.store.connect() as db:
            rows = db.execute(
                """SELECT r.status, count(*) AS count, min(r.created_at) AS oldest
                   FROM runs r JOIN cases c USING(thread_id) WHERE c.tenant_id=? GROUP BY r.status""",
                (actor.tenant_id,),
            ).fetchall()
        counts = {status: 0 for status in sorted(ACTIVE | TERMINAL)}
        counts.update({row['status']: row['count'] for row in rows})
        waiting = [row['oldest'] for row in rows if row['status'] in {'queued', 'retry_wait'}]
        return {'counts': counts, 'oldest_waiting_seconds': round(max(0, time.time() - min(waiting)), 2)
                if waiting else None}
