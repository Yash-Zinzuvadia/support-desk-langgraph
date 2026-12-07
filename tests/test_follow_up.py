"""Verify authorized follow-up, workflow-version handling, and request logging."""

import json
import logging
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app import create_app
from conftest import completed_case, decision_for
from support.graph import build_graph, initial_state
from support.models import DemoBackend
from support.service import CaseStateConflict, SupportService
from support.tools import ToolContext


@pytest.fixture
def api(store, tmp_path, demo_password):
    """Run the real API with an isolated pair of SQLite files."""
    checkpoint_db = tmp_path / 'checkpoints.sqlite'
    with TestClient(create_app(store.path, checkpoint_db), base_url='http://127.0.0.1') as client:
        yield client, checkpoint_db, demo_password


def login(client, username, password):
    """Replace the test client's session with the requested account."""
    assert client.post('/api/login', json={'username': username, 'password': password}).status_code == 200


def reply(data, message):
    """Build the same follow-up payload the browser sends."""
    return {'thread_id': data['thread_id'], 'clarification_id': data['clarification']['clarification_id'],
            'message': message}


def test_follow_up_restart_replay_and_approval(api, store):
    """Answer a persisted question, with replay protection on rotated IDs."""
    client, checkpoint_db, password = api
    login(client, 'alice', password)
    first = completed_case(client, client.post('/api/run', json={'message': 'I want a refund'}))
    assert first['status'] == 'waiting_clarification'
    assert 'provide your order ID' in first['answer']
    first_reply = reply(first, 'I need to check')
    second = completed_case(client, client.post('/api/follow-up', json=first_reply))
    assert second['thread_id'] == first['thread_id']
    assert second['clarification']['clarification_id'] != first['clarification']['clarification_id']
    assert client.post('/api/follow-up', json=first_reply).status_code == 409
    client.app.state.worker.stop()
    with TestClient(create_app(store.path, checkpoint_db), base_url='http://127.0.0.1') as restarted:
        login(restarted, 'alice', password)
        result = completed_case(restarted, restarted.post('/api/follow-up', json=reply(second, 'ord-1001')))
        assert result['thread_id'] == first['thread_id'] and result['status'] == 'waiting_approval'
        assert restarted.post('/api/follow-up', json=reply(second, 'ORD-1001')).status_code == 409
        login(restarted, 'supervisor', password)
        inspected = restarted.get('/api/thread', params={'id': first['thread_id']}).json()
        assert inspected['pause']['order_id'] == 'ORD-1001'
        assert inspected['trace'].count('triage') == 1
        assert any(entry['policy_version'] == 'demo-returns-v1' for entry in inspected['evidence'])


def test_clarification_is_case_specific_and_owner_only(api):
    """Enforce authorization before allowing any customer or staff reply."""
    client, _, password = api
    login(client, 'alice', password)
    one = completed_case(client, client.post('/api/run', json={'message': 'Track my order'}))
    two = completed_case(client, client.post('/api/run', json={'message': 'Track my order'}))
    payload = reply(one, 'ORD-1002')
    assert client.post('/api/follow-up', json={**payload, 'thread_id': two['thread_id']}).status_code == 409
    for viewer, status in [('bob', 404), ('carol', 404), ('agent', 403), ('supervisor', 403)]:
        login(client, viewer, password)
        assert client.post('/api/follow-up', json=payload).status_code == status
    login(client, 'alice', password)
    result = completed_case(client, client.post('/api/follow-up', json=payload))
    assert result['status'] == 'completed' and 'shipped' in result['answer']


def test_bad_replies_escalate_after_three_attempts(api):
    """Bound the number of clarification rounds in a single case."""
    client, _, password = api
    login(client, 'alice', password)
    result = completed_case(client, client.post('/api/run', json={'message': 'Track my order'}))
    for _ in range(3):
        result = completed_case(client, client.post('/api/follow-up', json=reply(result, 'I forgot')))
    assert result['status'] == 'escalated' and 'clarification' not in result


def test_legacy_pause_can_be_inspected_but_not_resumed(store, actors, tmp_path):
    """Give an incompatible paused case a safe read-only status."""
    service = SupportService(store, tmp_path / 'checkpoints.sqlite')
    thread_id = str(uuid4())
    scope = store.create_case(thread_id, actors['alice'])
    state = initial_state('Return ORD-1001')
    state['workflow_version'] = 1
    with service.checkpointer() as saver:
        graph = build_graph(DemoBackend(), saver)
        graph.invoke(state, service.config(thread_id), context=ToolContext(store, scope))
    result = service.inspect(actors['supervisor'], thread_id)
    assert result['status'] == 'requires_restart' and 'pause' not in result
    with pytest.raises(CaseStateConflict, match='older workflow'):
        service.resume(actors['supervisor'], thread_id, decision_for())


def test_request_logs_correlate_without_echoing_inputs(api, caplog):
    """Use server-generated request IDs and omit credentials and raw text."""
    client, _, password = api
    with caplog.at_level(logging.INFO, logger='support.requests'):
        login(client, 'alice', password)
        response = client.post('/api/run', json={'message': 'Track my order private-canary'},
                               headers={'X-Request-ID': 'caller-canary'})
    request_id = response.headers['X-Request-ID']
    assert str(UUID(request_id)) == request_id
    lines = [entry.getMessage() for entry in caplog.records if entry.name == 'support.requests']
    assert 'private-canary' not in str(lines) and 'caller-canary' not in str(lines) and password not in str(lines)
    event = next(json.loads(line) for line in lines if request_id in line)
    assert event['route'] == '/api/run' and event['status'] == 202
    assert event['case_id'] == response.json()['thread_id']
    assert event['run_id'] == response.json()['run_id']


def test_known_and_labeled_credentials_are_removed_before_checkpointing(api, store, monkeypatch):
    """Keep clearly identified credentials out of both model input and graph state."""
    client, checkpoint_db, password = api
    monkeypatch.setenv('GEMINI_API_KEY', 'configured-key-canary')
    login(client, 'alice', password)
    result = completed_case(client, client.post('/api/run', json={
        'message': 'Track my order. configured-key-canary\npassword: a secret with spaces\nAuthorization: Bearer another-canary',
    }))
    service = SupportService(store, checkpoint_db)
    with service.checkpointer() as saver:
        state = saver.get(service.config(result['thread_id']))['channel_values']
    assert '[redacted]' in state['request']
    assert all(value not in str(state) for value in (
        'configured-key-canary', 'a secret with spaces', 'another-canary',
    ))
