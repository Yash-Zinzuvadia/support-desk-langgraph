"""Verify proposal binding, safe action execution, and crash reconciliation."""

import json
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import create_app
from conftest import await_status, completed_case, decision_for
from support import returns, tools
from support.jobs import RunQueue, TERMINAL
from support.returns import SimulatedCommerce
from support.service import CaseStateConflict, SupportService
from support.worker import BackgroundWorker, CaseRuns


@pytest.fixture
def phase4(store, tmp_path, actors):
    """Use isolated business records, checkpoints, and seeded roles."""
    service = SupportService(store, tmp_path / 'checkpoints.sqlite')
    return service, actors['alice'], actors['supervisor']


def open_proposal(service, customer, supervisor):
    """Open an eligible case and retrieve the action shown to its supervisor."""
    case = service.start(customer, 'Return ORD-1001')
    assert case['status'] == 'waiting_approval'
    return case['thread_id'], service.inspect(supervisor, case['thread_id'])['pause']


def counts(service):
    """Check committed proposal, decision, action, and commerce row counts."""
    with service.store.connect() as db:
        return [db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                for table in ('return_proposals', 'return_decisions', 'return_actions', 'commerce_returns')]


def sign_in(client, username, password):
    """Authenticate a test request as a seeded user."""
    assert client.post('/api/login', json={'username': username, 'password': password}).status_code == 200


def test_exact_proposal_and_scoped_supervisor_api(store, tmp_path, demo_password, actors):
    """Bind the review to the shown UUID, digest, and authenticated supervisor."""
    app = create_app(store.path, tmp_path / 'checkpoints.sqlite')
    with TestClient(app, base_url='http://127.0.0.1') as client:
        sign_in(client, 'alice', demo_password)
        case = completed_case(client, client.post('/api/run', json={'message': 'Return ORD-1001'}))
        thread_id = case['thread_id']
        assert 'pause' not in case
        sign_in(client, 'supervisor', demo_password)
        proposal = client.get('/api/thread', params={'id': thread_id}).json()['pause']
        put = {'thread_id': thread_id, 'decision': decision_for(proposal, note='Staff-only note')}
        wrong = {'thread_id': thread_id, 'decision': {**put['decision'], 'proposal_digest': '0' * 64}}
        assert client.post('/api/resume', json=wrong).status_code == 409
        sign_in(client, 'south-supervisor', demo_password)
        assert client.post('/api/resume', json=put).status_code == 404
        sign_in(client, 'supervisor', demo_password)
        final = completed_case(client, client.post('/api/resume', json=put))
        assert final['return_id'].startswith('RET-')
        assert client.post('/api/resume', json=put).status_code == 409
        assert [entry['event'] for entry in final['return_audit']] == [
            'proposal_created', 'approved', 'action_started', 'action_completed',
        ]
        with store.connect() as db:
            proposal_row = db.execute('SELECT * FROM return_proposals').fetchone()
            terms = json.loads(proposal_row['terms'])
            decision = db.execute('SELECT * FROM return_decisions').fetchone()
            receipt = db.execute('SELECT * FROM commerce_returns').fetchone()
            assert terms['tenant_id'] == 'north' and terms['customer_id'] == actors['alice'].user_id
            assert terms['parameters'] == {'scope': 'entire_order'}
            assert {entry['source_id'] for entry in terms['evidence']} == {'order:ORD-1001', 'policy:demo-returns'}
            assert returns.digest(terms) == decision['digest'] == receipt['proposal_digest']
            assert decision['supervisor_id'] == actors['supervisor'].user_id
        sign_in(client, 'alice', demo_password)
        visible = client.get('/api/thread', params={'id': thread_id}).json()
        assert visible['return_id'] == final['return_id'] and 'return_audit' not in visible
        assert 'Staff-only note' not in json.dumps(visible)


@pytest.mark.parametrize('change', ['order', 'policy', 'parameters'])
def test_material_changes_require_fresh_approval(phase4, monkeypatch, change):
    """Reject changed facts, rule content, or proposal parameters before creation."""
    service, alice, supervisor = phase4
    thread_id, proposal = open_proposal(service, alice, supervisor)
    if change == 'order':
        with service.store.connect() as db:
            db.execute("UPDATE orders SET opened=1 WHERE tenant_id='north' AND id='ORD-1001'")
    elif change == 'policy':
        monkeypatch.setitem(tools.POLICY, 'return_window_days', 29)
    else:
        with service.store.connect() as db:
            raw = db.execute('SELECT terms FROM return_proposals WHERE id=?', (proposal['proposal_id'],)).fetchone()[0]
            terms = json.loads(raw)
            terms['parameters']['scope'] = 'arbitrary'
            db.execute('UPDATE return_proposals SET terms=? WHERE id=?', (json.dumps(terms), proposal['proposal_id']))
    end = service.resume(supervisor, thread_id, decision_for(proposal))
    assert end['status'] == 'escalated' and 'fresh approval' in end['answer']
    assert counts(service)[-1] == 0
    audit = service.inspect(supervisor, thread_id)['return_audit']
    if change in {'order', 'policy'}:
        assert audit[-1]['reason'] == f'{change}_changed' and audit[-1]['event'] == 'action_blocked'


def test_expired_proposal_cannot_be_decided(phase4, monkeypatch):
    """An expired saved proposal needs a new case and a new approval."""
    service, alice, supervisor = phase4
    thread_id, proposal = open_proposal(service, alice, supervisor)
    monkeypatch.setattr(returns, 'time', SimpleNamespace(time=lambda: proposal['expires_at'] + 1))
    assert service.inspect(supervisor, thread_id)['status'] == 'requires_restart'
    with pytest.raises(CaseStateConflict, match='expired'):
        service.resume(supervisor, thread_id, decision_for(proposal))
    assert counts(service) == [1, 0, 0, 0]


def test_decline_and_append_only_audit(phase4):
    """Record a decline without a simulator call and reject audit row edits."""
    service, alice, supervisor = phase4
    thread_id, proposal = open_proposal(service, alice, supervisor)
    end = service.resume(supervisor, thread_id, decision_for(proposal, approved=False))
    assert 'declined' in end['answer'] and 'return_id' not in end
    assert counts(service) == [1, 1, 0, 0]
    with service.store.connect() as db:
        with pytest.raises(sqlite3.IntegrityError, match='append-only'):
            db.execute('DELETE FROM return_audit')


def test_action_rechecks_supervisor_after_approval(phase4, monkeypatch):
    """Revoking the supervisor role after the decision blocks the new write."""
    service, alice, supervisor = phase4
    thread_id, proposal = open_proposal(service, alice, supervisor)
    normal = service.commerce.create_return

    def revoke_then_call(*args, **kwargs):
        """Move the actor out of the supervisor role before the simulator starts."""
        with service.store.connect() as db:
            db.execute("UPDATE users SET role='agent' WHERE id=?", (supervisor.user_id,))
        return normal(*args, **kwargs)

    monkeypatch.setattr(service.commerce, 'create_return', revoke_then_call)
    end = service.resume(supervisor, thread_id, decision_for(proposal))
    assert end['status'] == 'escalated' and 'no longer has permission' in end['answer']
    assert counts(service) == [1, 1, 1, 0]


def test_distinct_proposals_cannot_duplicate_a_full_order_return(phase4, actors):
    """Two approved cases for one order still produce only one simulator record."""
    service, alice, supervisor = phase4
    one, first = open_proposal(service, alice, supervisor)
    two, second = open_proposal(service, alice, supervisor)
    assert first['proposal_id'] != second['proposal_id']
    assert 'return_id' in service.resume(supervisor, one, decision_for(first))
    later = service.resume(supervisor, two, decision_for(second))
    assert later['status'] == 'escalated' and 'already exists' in later['answer']
    assert counts(service) == [2, 2, 2, 1]
    carol, south = actors['carol'], actors['south-supervisor']
    other_case, other_proposal = open_proposal(service, carol, south)
    assert 'return_id' in service.resume(south, other_case, decision_for(other_proposal))
    assert counts(service) == [3, 3, 3, 2]


def test_expiry_after_approval_prevents_new_action(phase4, monkeypatch):
    """An accepted decision cannot extend the proposal's lifetime."""
    service, alice, supervisor = phase4
    thread_id, proposal = open_proposal(service, alice, supervisor)
    normal = service.commerce.create_return

    def wait_past_expiry(*args, **kwargs):
        """Advance the action clock after the decision is committed."""
        monkeypatch.setattr(returns, 'time', SimpleNamespace(time=lambda: proposal['expires_at'] + 1))
        return normal(*args, **kwargs)

    monkeypatch.setattr(service.commerce, 'create_return', wait_past_expiry)
    result = service.resume(supervisor, thread_id, decision_for(proposal))
    assert result['status'] == 'escalated' and 'expired' in result['answer']
    assert counts(service) == [1, 1, 1, 0]


def wait_for_run(queue, actor, run_id):
    """Wait for the local worker to settle this test run."""
    until = time.monotonic() + 10
    while time.monotonic() < until:
        result = queue.get(actor, run_id)
        if result['status'] in TERMINAL:
            return result
        time.sleep(0.04)
    pytest.fail('Return run did not settle.')


@pytest.mark.parametrize('fault', ['before_commit', 'after_commit_once'])
def test_controlled_commerce_faults_follow_retry_policy(phase4, fault):
    """Retry lost responses and report bounded outages without inventing receipts."""
    service, alice, supervisor = phase4
    service.commerce.failure_mode = fault
    thread_id, proposal = open_proposal(service, alice, supervisor)
    queue = RunQueue(service.store)
    manager = CaseRuns(service, queue)
    run = manager.resume(supervisor, thread_id, 'human_approval', decision_for(proposal), str(uuid4()))
    worker = BackgroundWorker(service, queue, retry_base=0)
    worker.start()
    try:
        result = wait_for_run(queue, alice, run['run_id'])
        if fault == 'before_commit':
            assert result['status'] == 'failed' and result['attempts'] == 3
            assert counts(service) == [1, 1, 1, 0]
        else:
            assert result['status'] == 'completed' and result['attempts'] == 2
            assert counts(service) == [1, 1, 1, 1]
            case = manager.inspect(alice, thread_id)
            assert 'return_id' in case
            scope = service.store.case_scope(thread_id, alice)
            key = f"simulated-return:{proposal['proposal_id']}"
            assert service.commerce.create_return(thread_id, scope, proposal, key) == case['return_id']
    finally:
        worker.stop()


@pytest.mark.parametrize('cancel_after_crash', [False, True])
def test_process_crash_after_committed_return_recovers_one_receipt(phase4, cancel_after_crash):
    """Exit after the simulator commit, then reconcile even if the run was cancelled."""
    service, alice, supervisor = phase4
    thread_id, proposal = open_proposal(service, alice, supervisor)
    queue = RunQueue(service.store)
    manager = CaseRuns(service, queue)
    run = manager.resume(supervisor, thread_id, 'human_approval', decision_for(proposal), str(uuid4()))
    code = """
import os, sys
from support.jobs import RunQueue
from support.returns import SimulatedCommerce
from support.service import SupportService
from support.storage import SupportStore
from support.worker import WorkerLock

class CrashAfterCommit(SimulatedCommerce):
    def create_return(self, *args, **kwargs):
        super().create_return(*args, **kwargs)
        os._exit(41)

store = SupportStore(sys.argv[1])
lock = WorkerLock(store.path)
lock.acquire()
job = RunQueue(store).claim()
SupportService(store, sys.argv[2], commerce=CrashAfterCommit(store)).execute_run(job, lambda: None)
"""
    child = subprocess.run([sys.executable, '-B', '-c', code, str(service.store.path), str(service.checkpoint_db)],
                           check=False, timeout=20)
    assert child.returncode == 41
    with service.store.connect() as db:
        saved_receipt = db.execute('SELECT id FROM commerce_returns').fetchone()[0]
        assert db.execute('SELECT status FROM return_actions').fetchone()[0] == 'pending'
    if cancel_after_crash:
        queue.cancel(alice, run['run_id'])
    worker = BackgroundWorker(service, queue, retry_base=0)
    worker.start()
    try:
        result = wait_for_run(queue, alice, run['run_id'])
        assert result['status'] == ('cancelled' if cancel_after_crash else 'completed')
        assert result['attempts'] == (1 if cancel_after_crash else 2)
        assert manager.inspect(alice, thread_id)['return_id'] == saved_receipt
        assert counts(service) == [1, 1, 1, 1]
        staff = manager.inspect(supervisor, thread_id)
        assert [entry['event'] for entry in staff['return_audit']].count('action_completed') == 1
    finally:
        worker.stop()
