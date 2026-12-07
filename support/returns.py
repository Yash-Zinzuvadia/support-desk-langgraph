"""Persist exact return proposals, supervisor decisions, and simulator outcomes."""

import hashlib
import json
import os
import time
from uuid import uuid4

from . import tools
from .context import json_data
from .knowledge import current_return_reference
from .knowledge_answers import KB_TOOL
from .run_errors import RetryableCommerceError, RunStopped
from .schemas import RecordedDecision
from .storage import CaseScope, SupportStore, order_view, scoped_order_row

PROPOSAL_TTL_SECONDS = 15 * 60
BLOCK_REASONS = {
    'proposal_changed': 'The proposal does not match the saved action. Start a new case for fresh approval.',
    'proposal_expired': 'The return proposal expired. Start a new case for fresh approval.',
    'order_changed': 'The order facts changed. Start a new case for fresh approval.',
    'policy_changed': 'The return policy changed. Start a new case for fresh approval.',
    'approval_missing': 'A matching supervisor approval is required.',
    'approval_changed': 'The supervisor no longer has permission to authorize this action.',
    'return_exists': 'A simulated return already exists for this order.',
}


class ReturnBlocked(ValueError):
    """Carry a safe reason when an approval or action cannot proceed."""

    def __init__(self, reason: str):
        """Keep a stable reason code and its public explanation."""
        self.reason = reason
        super().__init__(BLOCK_REASONS[reason])


def digest(data: dict) -> str:
    """Hash a deterministic JSON representation of proposal terms."""
    return hashlib.sha256(json_data(data).encode('utf-8')).hexdigest()


def audit(db, proposal_id: str, event: str, *, actor_id=None, reason=None) -> None:
    """Append one audit event for each durable state change of a proposal."""
    db.execute(
        """INSERT INTO return_audit (proposal_id,event,actor_id,reason,created_at)
           VALUES (?,?,?,?,?) ON CONFLICT(proposal_id,event) DO NOTHING""",
        (proposal_id, event, actor_id, reason, time.time()),
    )


def saved_terms(row) -> dict:
    """Check the saved digest and its link to the indexed proposal columns."""
    try:
        terms = json.loads(row['terms'])
        keys = ('id', 'thread_id', 'tenant_id', 'customer_id', 'order_id', 'created_at', 'expires_at')
        valid = (digest(terms) == row['digest'] and all(terms[key] == row[key] for key in keys)
                 and terms['action'] == 'create_simulated_return' and terms['parameters'] == {'scope': 'entire_order'})
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        raise ReturnBlocked('proposal_changed')
    return terms


def matching_proposal(db, thread_id: str, scope: CaseScope, proposal: dict):
    """Read the exact proposal under the case owner and verify its fingerprint."""
    row = db.execute(
        """SELECT p.* FROM return_proposals p JOIN cases c USING(thread_id)
           WHERE p.id=? AND p.thread_id=? AND p.tenant_id=? AND p.customer_id=?
             AND p.tenant_id=c.tenant_id AND p.customer_id=c.customer_id""",
        (proposal['proposal_id'], thread_id, scope.tenant_id, scope.customer_id),
    ).fetchone()
    if row is None or row['digest'] != proposal['proposal_digest']:
        raise ReturnBlocked('proposal_changed')
    saved_terms(row)
    return row


def public_proposal(row) -> dict:
    """Return the action details a supervisor needs to approve."""
    terms = saved_terms(row)
    return {'proposal_id': row['id'], 'proposal_digest': row['digest'],
            'order_id': row['order_id'], 'expires_at': row['expires_at'],
            'action': terms['action'], 'policy_version': terms['policy_version'],
            'policy_citation': terms.get('policy_passage', {}).get('citation')}


def proposal_expired(proposal: dict) -> bool:
    """Check whether the proposed action can still be approved."""
    return time.time() >= proposal['expires_at']


def check_supervisor(db, supervisor_id: int, tenant_id: str) -> None:
    """Recheck the approving account inside the write transaction."""
    row = db.execute('SELECT role, tenant_id FROM users WHERE id=?', (supervisor_id,)).fetchone()
    if row is None or row['role'] != 'supervisor' or row['tenant_id'] != tenant_id:
        raise ReturnBlocked('approval_changed')


def current_facts(db, row, terms: dict) -> None:
    """Reject expired proposals or changes in order facts and executable policy."""
    if time.time() >= row['expires_at']:
        raise ReturnBlocked('proposal_expired')
    if terms['policy_version'] != tools.POLICY_VERSION or terms['policy_digest'] != digest(tools.POLICY):
        raise ReturnBlocked('policy_changed')
    scope = CaseScope(row['tenant_id'], row['customer_id'])
    if not terms.get('policy_passage') or not current_return_reference(
            db, scope, terms['policy_passage'], tools.POLICY, tools.POLICY_VERSION):
        raise ReturnBlocked('policy_changed')
    order = scoped_order_row(db, scope, row['order_id'])
    if order is None or dict(order) != terms['order_facts'] or not tools.return_eligible(order_view(order)):
        raise ReturnBlocked('order_changed')


def check_action_run(db, run_id: str | None, thread_id: str, supervisor_id: int) -> None:
    """Resolve cancellation and expiry at the simulator's write boundary."""
    if run_id is None:
        return
    run = db.execute("""SELECT status,cancel_requested,deadline_at FROM runs
                        WHERE id=? AND thread_id=? AND actor_id=? AND operation='human_approval'""",
                     (run_id, thread_id, supervisor_id)).fetchone()
    if run is None:
        raise ReturnBlocked('approval_missing')
    if run['status'] != 'running' or run['cancel_requested']:
        raise RunStopped('cancel_requested')
    if time.time() >= run['deadline_at']:
        raise RunStopped('deadline')


class SimulatedCommerce:
    """Commit a simulated return and support retrying with the same key."""

    def __init__(self, store: SupportStore, failure_mode=None):
        """Select a controlled failure for the local interview demonstration."""
        self.store = store
        self.failure_mode = failure_mode or os.getenv('SUPPORT_COMMERCE_FAILURE', 'none')
        if self.failure_mode not in {'none', 'before_commit', 'after_commit_once'}:
            raise ValueError('Choose none, before_commit, or after_commit_once for SUPPORT_COMMERCE_FAILURE.')

    def create_return(self, thread_id: str, scope: CaseScope, proposal: dict, key: str, *, run_id=None) -> str:
        """Return an earlier receipt or validate and commit one new simulator record."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = matching_proposal(db, thread_id, scope, proposal)
            action = db.execute('SELECT idempotency_key FROM return_actions WHERE proposal_id=?', (row['id'],)).fetchone()
            if action is None or action['idempotency_key'] != key:
                raise ReturnBlocked('approval_missing')
            receipt = db.execute('SELECT * FROM commerce_returns WHERE idempotency_key=?', (key,)).fetchone()
            if receipt:
                if receipt['proposal_id'] != row['id'] or receipt['proposal_digest'] != row['digest']:
                    raise ReturnBlocked('proposal_changed')
                return receipt['id']
            approval = db.execute('SELECT * FROM return_decisions WHERE proposal_id=?', (row['id'],)).fetchone()
            if approval is None or not approval['approved'] or approval['digest'] != row['digest']:
                raise ReturnBlocked('approval_missing')
            check_action_run(db, run_id, thread_id, approval['supervisor_id'])
            check_supervisor(db, approval['supervisor_id'], row['tenant_id'])
            current_facts(db, row, saved_terms(row))
            if self.failure_mode == 'before_commit':
                raise RetryableCommerceError('commerce_unavailable')
            return_id = f'RET-{uuid4().hex}'
            inserted = db.execute(
                """INSERT INTO commerce_returns (id,idempotency_key,proposal_id,proposal_digest,tenant_id,order_id,created_at)
                   VALUES (?,?,?,?,?,?,?) ON CONFLICT(tenant_id,order_id) DO NOTHING""",
                (return_id, key, row['id'], row['digest'], row['tenant_id'], row['order_id'], time.time()),
            )
            if inserted.rowcount != 1:
                raise ReturnBlocked('return_exists')
        # The simulator has committed. A lost response here leaves a real receipt to recover.
        if self.failure_mode == 'after_commit_once':
            raise RetryableCommerceError('commerce_response_lost')
        return return_id


class ReturnWorkflow:
    """Connect an exact proposal and decision to a durable simulator receipt."""

    def __init__(self, store: SupportStore, commerce: SimulatedCommerce | None = None):
        """Use one application store and the configured simulator adapter."""
        self.store = store
        self.commerce = commerce

    def prepare(self, thread_id: str, scope: CaseScope, order_id: str, evidence: list[dict]) -> dict:
        """Persist one exact proposal for the case before showing an approval prompt."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM return_proposals WHERE thread_id=?', (thread_id,)).fetchone()
            if previous:
                if (previous['tenant_id'], previous['customer_id'], previous['order_id']) != (
                    scope.tenant_id, scope.customer_id, order_id,
                ):
                    raise ReturnBlocked('proposal_changed')
                current_facts(db, previous, saved_terms(previous))
                return public_proposal(previous)
            order = scoped_order_row(db, scope, order_id)
            observations = {entry['tool']: entry for entry in evidence}
            if order is None or order_view(order) != observations['get_order']['result'] or not tools.return_eligible(order_view(order)):
                raise ReturnBlocked('order_changed')
            policy = observations['get_return_policy']
            if policy['policy_version'] != tools.POLICY_VERSION or policy['result'] != tools.POLICY:
                raise ReturnBlocked('policy_changed')
            passages = observations.get(KB_TOOL, {}).get('result', {}).get('passages', [])
            if len(passages) != 1 or not current_return_reference(
                    db, scope, passages[0], tools.POLICY, tools.POLICY_VERSION):
                raise ReturnBlocked('policy_changed')
            now = time.time()
            proposal_id = str(uuid4())
            terms = {
                'id': proposal_id, 'thread_id': thread_id, 'tenant_id': scope.tenant_id,
                'customer_id': scope.customer_id, 'order_id': order_id,
                'action': 'create_simulated_return', 'parameters': {'scope': 'entire_order'},
                'created_at': now, 'expires_at': now + PROPOSAL_TTL_SECONDS, 'order_facts': dict(order),
                'policy_version': tools.POLICY_VERSION, 'policy_digest': digest(tools.POLICY),
                'policy_passage': passages[0],
                'evidence': [{key: entry[key] for key in ('tool', 'source_id', 'policy_version', 'observed_at', 'result')}
                             for entry in observations.values() if entry['tool'] != KB_TOOL],
            }
            db.execute(
                """INSERT INTO return_proposals (id,thread_id,tenant_id,customer_id,order_id,terms,digest,created_at,expires_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (proposal_id, thread_id, scope.tenant_id, scope.customer_id, order_id,
                 json_data(terms), digest(terms), now, terms['expires_at']),
            )
            audit(db, proposal_id, 'proposal_created')
            return public_proposal(db.execute('SELECT * FROM return_proposals WHERE id=?', (proposal_id,)).fetchone())

    def decide(self, thread_id: str, scope: CaseScope, proposal: dict, decision: RecordedDecision) -> None:
        """Record one authenticated decision on the exact proposal, safely on replay."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = matching_proposal(db, thread_id, scope, proposal)
            if (decision.proposal_id, decision.proposal_digest) != (row['id'], row['digest']):
                raise ReturnBlocked('proposal_changed')
            previous = db.execute('SELECT * FROM return_decisions WHERE proposal_id=?', (row['id'],)).fetchone()
            decisions = (decision.supervisor_id, row['digest'], decision.approved, decision.note)
            if previous:
                if tuple(previous[key] for key in ('supervisor_id', 'digest', 'approved', 'note')) != decisions:
                    raise ReturnBlocked('proposal_changed')
                return
            check_supervisor(db, decision.supervisor_id, scope.tenant_id)
            if time.time() >= row['expires_at']:
                raise ReturnBlocked('proposal_expired')
            db.execute('INSERT INTO return_decisions VALUES (?,?,?,?,?,?)', (row['id'], *decisions, time.time()))
            audit(db, row['id'], 'approved' if decision.approved else 'declined', actor_id=decision.supervisor_id)

    def execute(self, thread_id: str, scope: CaseScope, proposal: dict, *, run_id=None) -> str:
        """Record the stable key, call commerce, and save the actual receipt."""
        proposal_id = proposal['proposal_id']
        key = f'simulated-return:{proposal_id}'
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            matching_proposal(db, thread_id, scope, proposal)
            db.execute(
                """INSERT INTO return_actions (proposal_id,idempotency_key,status) VALUES (?,?,'pending')
                   ON CONFLICT(proposal_id) DO NOTHING""", (proposal_id, key),
            )
            action = db.execute('SELECT * FROM return_actions WHERE proposal_id=?', (proposal_id,)).fetchone()
            if action['idempotency_key'] != key:
                raise ReturnBlocked('proposal_changed')
            if action['status'] == 'completed':
                return action['return_id']
            if action['status'] == 'blocked':
                raise ReturnBlocked(action['reason'])
            audit(db, proposal_id, 'action_started')
        try:
            receipt = (self.commerce or SimulatedCommerce(self.store)).create_return(
                thread_id, scope, proposal, key, run_id=run_id,
            )
        except ReturnBlocked as error:
            with self.store.connect() as db:
                changed = db.execute("UPDATE return_actions SET status='blocked',reason=? WHERE proposal_id=? AND status='pending'",
                                     (error.reason, proposal_id))
                if changed.rowcount:
                    audit(db, proposal_id, 'action_blocked', reason=error.reason)
            raise
        return self.reconcile(thread_id, expected_receipt=receipt)

    def reconcile(self, thread_id: str, *, expected_receipt=None) -> str | None:
        """Record success from an existing simulator receipt without repeating the action."""
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            receipt = db.execute(
                """SELECT r.id, p.id AS proposal_id FROM return_proposals p
                   JOIN return_actions a ON a.proposal_id=p.id
                   JOIN commerce_returns r ON r.proposal_id=p.id AND r.idempotency_key=a.idempotency_key
                   WHERE p.thread_id=? AND r.proposal_digest=p.digest
                     AND r.order_id=p.order_id AND r.tenant_id=p.tenant_id AND a.status IN ('pending','completed')""",
                (thread_id,),
            ).fetchone()
            if expected_receipt is not None and (receipt is None or expected_receipt != receipt['id']):
                raise ReturnBlocked('proposal_changed')
            if receipt is None:
                return None
            db.execute("UPDATE return_actions SET status='completed',return_id=?,reason=NULL WHERE proposal_id=?",
                       (receipt['id'], receipt['proposal_id']))
            audit(db, receipt['proposal_id'], 'action_completed')
            return receipt['id']

    def case_details(self, thread_id: str, *, staff=False) -> dict:
        """Expose the safe action summary for an already-authorized case."""
        with self.store.connect() as db:
            row = db.execute(
                """SELECT p.id, a.status, a.return_id, a.reason FROM return_proposals p
                   LEFT JOIN return_actions a ON a.proposal_id=p.id WHERE p.thread_id=?""", (thread_id,),
            ).fetchone()
            if row is None:
                return {}
            details = {'return_id': row['return_id']} if row['return_id'] else {}
            if staff:
                details['return_action'] = {'status': row['status'], 'reason': row['reason']}
                details['return_audit'] = [
                    dict(entry) for entry in db.execute(
                        'SELECT event, actor_id, reason, created_at FROM return_audit WHERE proposal_id=? ORDER BY seq',
                        (row['id'],),
                    )
                ]
            return details
