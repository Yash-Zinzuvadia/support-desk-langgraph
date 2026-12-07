"""Create an isolated copy of the seeded SQLite data for each test."""

import pytest
from time import monotonic, sleep
from uuid import uuid4

from support.seed import seed_demo
from support.storage import Actor, SupportStore
from support.jobs import TERMINAL


def decision_for(pause=None, *, approved=True, note=''):
    """Build an approval bound to a shown proposal or a dummy for access tests."""
    proposal = pause or {'proposal_id': str(uuid4()), 'proposal_digest': '0' * 64}
    return {'approved': approved, 'note': note, 'proposal_id': proposal['proposal_id'],
            'proposal_digest': proposal['proposal_digest']}


def await_status(client, run_id):
    """Poll the authenticated API until a queued run reaches a terminal state."""
    deadline = monotonic() + 12
    while monotonic() < deadline:
        response = client.get(f'/api/runs/{run_id}')
        assert response.status_code == 200, response.text
        result = response.json()
        if result['status'] in TERMINAL:
            return result
        sleep(0.04)
    pytest.fail('The run did not settle before the test timeout.')


def completed_case(client, response):
    """Check that a submission is asynchronous, then read its finished case."""
    assert response.status_code == 202, response.text
    run = await_status(client, response.json()['run_id'])
    assert run['status'] == 'completed', run
    case = client.get('/api/thread', params={'id': run['thread_id']})
    assert case.status_code == 200, case.text
    return case.json()

@pytest.fixture(scope='session')
def demo_password():
    return 'test-only fixture password'


@pytest.fixture(scope='session')
def seeded_store(tmp_path_factory, demo_password):
    store = SupportStore(tmp_path_factory.mktemp('seed') / 'support.sqlite')
    seed_demo(store, demo_password)
    return store


@pytest.fixture
def store(seeded_store, tmp_path):
    store = SupportStore(tmp_path / 'support.sqlite')
    with seeded_store.connect() as src, store.connect() as dst:
        src.backup(dst)
    return store


@pytest.fixture
def actors(store):
    with store.connect() as db:
        rows = db.execute('SELECT id AS user_id, username, tenant_id, role FROM users').fetchall()
    return {row['username']: Actor(**dict(row)) for row in rows}
