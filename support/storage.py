"""Application records and scoped queries, separate from LangGraph checkpoints."""

import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from .knowledge_schema import KNOWLEDGE_SCHEMA, RICH_KNOWLEDGE_SCHEMA
from .ops_schema import OPERATIONS_SCHEMA

SCHEMA_VERSION = 6

Role = Literal['customer', 'agent', 'supervisor']
BUSY_TIMEOUT_MS = 5000


@dataclass(frozen=True)
class Actor:
    """The identity and tenant role resolved from an authenticated session."""

    user_id: int
    tenant_id: str
    username: str
    role: Role


@dataclass(frozen=True)
class CaseScope:
    """The tenant and customer keys a case may use to read order data."""

    tenant_id: str
    customer_id: int


class CaseNotFound(LookupError):
    """Missing and inaccessible cases have the same public error."""


class CaseForbidden(PermissionError):
    """The authenticated user's role does not allow the case operation."""


def scoped_order_row(db, scope: CaseScope, order_id: str):
    """Read stored order facts within the caller's transaction and case scope."""
    return db.execute(
        """SELECT id, item, shipping_status, delivered_on, opened FROM orders
           WHERE tenant_id = ? AND customer_id = ? AND id = ?""",
        (scope.tenant_id, scope.customer_id, order_id),
    ).fetchone()


def order_view(row) -> dict:
    """Project the fields used by the return rule and read-only tools."""
    delivered = date.fromisoformat(row['delivered_on']) if row['delivered_on'] else None
    return {
        'order_id': row['id'], 'item': row['item'], 'status': row['shipping_status'],
        'days_since_delivery': (date.today() - delivered).days if delivered else None,
        'opened': bool(row['opened']),
    }


SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    role TEXT NOT NULL CHECK (role IN ('customer', 'agent', 'supervisor')),
    password_hash TEXT NOT NULL,
    UNIQUE (tenant_id, id)
);
CREATE TABLE IF NOT EXISTS customers (
    tenant_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, user_id),
    FOREIGN KEY (tenant_id, user_id) REFERENCES users(tenant_id, id)
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS orders (
    tenant_id TEXT NOT NULL,
    id TEXT NOT NULL,
    customer_id INTEGER NOT NULL,
    item TEXT NOT NULL CHECK (length(item) BETWEEN 1 AND 160),
    shipping_status TEXT NOT NULL CHECK (shipping_status IN ('processing', 'shipped', 'delivered')),
    delivered_on TEXT,
    opened INTEGER NOT NULL CHECK (opened IN (0, 1)),
    PRIMARY KEY (tenant_id, id),
    FOREIGN KEY (tenant_id, customer_id) REFERENCES customers(tenant_id, user_id),
    CHECK ((shipping_status = 'delivered') = (delivered_on IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS cases (
    thread_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    customer_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY (tenant_id, customer_id) REFERENCES customers(tenant_id, user_id)
);
PRAGMA user_version = 1;
"""

RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL REFERENCES cases(thread_id),
    actor_id INTEGER NOT NULL REFERENCES users(id),
    request_id TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('start', 'clarify', 'human_approval')),
    payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued','running','retry_wait','completed','failed','cancelled','expired')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
    created_at REAL NOT NULL,
    available_at REAL NOT NULL,
    deadline_at REAL NOT NULL,
    first_started_at REAL,
    finished_at REAL,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS runs_one_active ON runs(thread_id)
WHERE status IN ('queued', 'running', 'retry_wait');
CREATE INDEX IF NOT EXISTS runs_case_order ON runs(thread_id, seq DESC);
CREATE INDEX IF NOT EXISTS runs_ready ON runs(status, available_at, seq);
CREATE INDEX IF NOT EXISTS cases_tenant ON cases(tenant_id, thread_id);
PRAGMA user_version = 2;
"""

RETURN_SCHEMA = """
CREATE TABLE IF NOT EXISTS return_proposals (
    id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL UNIQUE REFERENCES cases(thread_id),
    tenant_id TEXT NOT NULL,
    customer_id INTEGER NOT NULL,
    order_id TEXT NOT NULL,
    terms TEXT NOT NULL,
    digest TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL CHECK (expires_at > created_at),
    FOREIGN KEY (tenant_id, customer_id) REFERENCES customers(tenant_id, user_id),
    FOREIGN KEY (tenant_id, order_id) REFERENCES orders(tenant_id, id)
);
CREATE TABLE IF NOT EXISTS return_decisions (
    proposal_id TEXT PRIMARY KEY REFERENCES return_proposals(id),
    supervisor_id INTEGER NOT NULL REFERENCES users(id),
    digest TEXT NOT NULL,
    approved INTEGER NOT NULL CHECK (approved IN (0, 1)),
    note TEXT NOT NULL,
    decided_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS commerce_returns (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    proposal_id TEXT NOT NULL UNIQUE REFERENCES return_proposals(id),
    proposal_digest TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (tenant_id, order_id),
    FOREIGN KEY (tenant_id, order_id) REFERENCES orders(tenant_id, id)
);
CREATE TABLE IF NOT EXISTS return_actions (
    proposal_id TEXT PRIMARY KEY REFERENCES return_proposals(id),
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'blocked')),
    return_id TEXT UNIQUE REFERENCES commerce_returns(id),
    reason TEXT,
    CHECK ((status = 'completed') = (return_id IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS return_audit (
    seq INTEGER PRIMARY KEY,
    proposal_id TEXT NOT NULL REFERENCES return_proposals(id),
    event TEXT NOT NULL,
    actor_id INTEGER REFERENCES users(id),
    reason TEXT,
    created_at REAL NOT NULL,
    UNIQUE (proposal_id, event)
);
CREATE TRIGGER IF NOT EXISTS return_audit_no_update BEFORE UPDATE ON return_audit
BEGIN SELECT RAISE(ABORT, 'Return audit events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS return_audit_no_delete BEFORE DELETE ON return_audit
BEGIN SELECT RAISE(ABORT, 'Return audit events are append-only'); END;
PRAGMA user_version = 3;
"""


class SupportStore:
    """Open the application database and perform scoped queries."""

    def __init__(self, path: str | Path):
        """Keep the path used to open short-lived SQLite connections."""
        self.path = Path(path)

    @contextmanager
    def connect(self):
        """Commit or roll back the caller's database work and close the connection."""
        with closing(sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys = ON')
            with db:
                yield db

    def initialize(self):
        """Create or migrate the application schema without changing checkpoints."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode = WAL')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if 0 <= version < SCHEMA_VERSION:
                initial = SCHEMA if version == 0 else ''
                runs = RUN_SCHEMA if version < 2 else ''
                returns = RETURN_SCHEMA if version < 3 else ''
                knowledge = KNOWLEDGE_SCHEMA if version < 4 else ''
                rich_knowledge = RICH_KNOWLEDGE_SCHEMA if version < 5 else ''
                db.executescript(f'BEGIN IMMEDIATE;\n{initial}\n{runs}\n{returns}\n'
                                 f'{knowledge}\n{rich_knowledge}\n{OPERATIONS_SCHEMA}\nCOMMIT;')
            elif version != SCHEMA_VERSION:
                raise RuntimeError(f'Unsupported application database schema version {version}.')

    def create_case(self, thread_id: str, actor: Actor) -> CaseScope:
        """Bind a new case to the authenticated customer."""
        if actor.role != 'customer':
            raise CaseForbidden('Only customers can open a case.')
        with self.connect() as db:
            db.execute(
                'INSERT INTO cases (thread_id, tenant_id, customer_id) VALUES (?, ?, ?)',
                (thread_id, actor.tenant_id, actor.user_id),
            )
        return CaseScope(actor.tenant_id, actor.user_id)

    def case_scope(self, thread_id: str, actor: Actor) -> CaseScope:
        """Resolve a visible case under customer ownership or same-tenant staff access."""
        with self.connect() as db:
            row = db.execute(
                """SELECT tenant_id, customer_id FROM cases
                WHERE thread_id = ? AND tenant_id = ? AND (? != 'customer' OR customer_id = ?)""",
                (thread_id, actor.tenant_id, actor.role, actor.user_id),
            ).fetchone()
        if row is None:
            raise CaseNotFound('Case not found.')
        return CaseScope(row['tenant_id'], row['customer_id'])

    def read_actor(self, user_id: int) -> Actor | None:
        """Resolve current role and tenant for the authenticated job submitter."""
        with self.connect() as db:
            row = db.execute('SELECT id AS user_id, tenant_id, username, role FROM users WHERE id=?',
                             (user_id,)).fetchone()
        return Actor(**dict(row)) if row else None

    def read_order(self, scope: CaseScope, order_id: str) -> dict | None:
        """Return only the fields needed by tools for an owned order."""
        with self.connect() as db:
            row = scoped_order_row(db, scope, order_id)
        return order_view(row) if row else None
