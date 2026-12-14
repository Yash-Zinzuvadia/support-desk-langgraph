"""Test authenticated HTTP requests, role permissions, and case isolation."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import create_app
from conftest import completed_case, decision_for
from support.auth import SESSION_COOKIE, token_hash
from support.graph import build_graph, initial_state
from support.models import DemoBackend
from support.seed import seed_demo


@pytest.fixture
def application(store, tmp_path):
    return create_app(store.path, tmp_path / 'checkpoints.sqlite')


@pytest.fixture
def client(application):
    with TestClient(application, base_url='http://127.0.0.1') as client:
        yield client


@pytest.fixture
def sign_in(client, demo_password):
    def login(username):
        response = client.post('/api/login', json={'username': username, 'password': demo_password})
        assert response.status_code == 200, response.text
        return response

    return login


def test_analytics_requires_staff_and_a_supported_question(client, sign_in, monkeypatch):
    monkeypatch.delenv('RETAIL_WAREHOUSE_DSN', raising=False)
    path = '/api/analytics/returns'
    question = {'question': 'Which categories had the highest return rates in 2025-05?'}
    assert client.post(path, json=question).status_code == 401
    sign_in('alice')
    assert client.post(path, json=question).status_code == 403
    sign_in('agent')
    assert client.post(path, json={**question, 'tenant': 'south'}).status_code == 422
    for unsupported in ('Show revenue in 2025-05', 'Return rates in 2025-13', 'Return rates in 2025-04 and 2025-05'):
        assert client.post(path, json={'question': unsupported}).status_code == 422
    assert client.post(path, json=question).status_code == 503


def test_session_cookie_and_logout(client, sign_in, store):
    assert client.get('/').status_code == 200
    assert client.get('/health').json() == {'status': 'ok'}
    assert client.get('/api/me').status_code == 401

    response = sign_in('alice')
    assert response.json() == {'username': 'alice', 'role': 'customer', 'tenant': 'north'}
    assert response.headers['cache-control'] == 'no-store'
    assert 'HttpOnly' in response.headers['set-cookie']
    assert 'SameSite=strict' in response.headers['set-cookie']
    token = client.cookies.get(SESSION_COOKIE)
    with store.connect() as db:
        password_hash = db.execute("SELECT password_hash FROM users WHERE username = 'alice'").fetchone()[0]
        stored_token = db.execute('SELECT token_hash FROM sessions').fetchone()[0]
    assert password_hash.startswith('$argon2id$')
    assert stored_token == token_hash(token) and stored_token != token
    assert client.get('/api/me').json()['username'] == 'alice'

    assert client.post('/api/logout').status_code == 204
    client.cookies.set(SESSION_COOKIE, token)
    assert client.get('/api/me').status_code == 401


def test_incorrect_login_and_invalid_input_are_sanitized(client):
    responses = [
        client.post('/api/login', json={'username': name, 'password': 'wrong password'})
        for name in ('alice', 'unknown')
    ]
    assert all(response.status_code == 401 for response in responses)
    assert responses[0].json() == responses[1].json()
    assert SESSION_COOKIE not in client.cookies

    secret_marker = 'fake-secret-that-must-not-be-echoed'
    invalid = client.post('/api/login', json={'username': [], 'password': secret_marker, 'role': 'supervisor'})
    assert invalid.status_code == 422 and secret_marker not in invalid.text


def test_expired_session(client, sign_in, store):
    sign_in('alice')
    with store.connect() as db:
        db.execute('UPDATE sessions SET expires_at = 0')
    assert client.get('/api/me').status_code == 401
    assert client.post('/api/run', json={'message': 'Track ORD-1002'}).status_code == 401


def test_run_and_resume_role_boundaries(client, sign_in):
    assert client.post('/api/run', json={'message': 'Return ORD-1001'}).status_code == 401
    sign_in('alice')
    result = client.post('/api/run', json={'message': 'Return ORD-1001'})
    data = completed_case(client, result)
    assert data['status'] == 'waiting_approval'
    assert set(data) == {'answer', 'mode', 'status', 'thread_id'}
    case_id = data['thread_id']
    query = {'id': case_id}
    decision = {'thread_id': case_id, 'decision': decision_for()}
    assert client.get('/api/thread', params=query).json() == data
    assert client.post('/api/resume', json=decision).status_code == 403

    sign_in('agent')
    staff = client.get('/api/thread', params=query).json()
    assert staff['evidence'][0]['result']['item'] == 'Headphones'
    assert 'pause' not in staff
    assert client.post('/api/resume', json=decision).status_code == 403
    assert client.post('/api/run', json={'message': 'Return ORD-1001'}).status_code == 403

    sign_in('supervisor')
    approval = client.get('/api/thread', params=query).json()['pause']
    assert approval['order_id'] == 'ORD-1001'
    decision['decision'] = decision_for(approval)
    forged = {'thread_id': case_id, 'decision': {**decision['decision'], 'supervisor_id': 1}}
    assert client.post('/api/resume', json=forged).status_code == 422
    end = client.post('/api/resume', json=decision)
    assert completed_case(client, end)['status'] == 'completed'
    assert client.post('/api/resume', json=decision).status_code == 409


@pytest.mark.parametrize('viewer', ['bob', 'carol', 'south-supervisor'])
def test_cross_scope_denial_before_checkpoint_read(client, sign_in, application, monkeypatch, viewer):
    sign_in('alice')
    case_id = completed_case(client, client.post('/api/run', json={'message': 'Return ORD-1001'}))['thread_id']
    sign_in(viewer)

    def fail_if_read():
        pytest.fail('Unauthorized caller reached the checkpoint database.')

    monkeypatch.setattr(application.state.service, 'checkpointer', fail_if_read)
    for thread_id in (case_id, str(uuid4())):
        read = client.get('/api/thread', params={'id': thread_id})
        resume = client.post('/api/resume', json={'thread_id': thread_id, 'decision': decision_for()})
        assert read.status_code == resume.status_code == 404
        assert read.json() == resume.json() == {'detail': 'Case not found.'}


def test_checkpoint_without_case_mapping_is_inaccessible(client, sign_in, application):
    service = application.state.service
    case_id = str(uuid4())
    with service.checkpointer() as saver:
        graph = build_graph(DemoBackend(), saver)
        graph.invoke(initial_state('Hello'), service.config(case_id))
    sign_in('supervisor')
    assert client.get('/api/thread', params={'id': case_id}).status_code == 404
    decision = {'thread_id': case_id, 'decision': decision_for()}
    assert client.post('/api/resume', json=decision).status_code == 404


def test_authenticated_access_survives_app_restart(client, sign_in, application, store, tmp_path):
    sign_in('alice')
    case_id = completed_case(client, client.post('/api/run', json={'message': 'Return ORD-1001'}))['thread_id']
    token = client.cookies.get(SESSION_COOKIE)
    application.state.worker.stop()
    restarted = create_app(store.path, tmp_path / 'checkpoints.sqlite')
    with TestClient(restarted, base_url='http://127.0.0.1') as second:
        second.cookies.set(SESSION_COOKIE, token)
        assert second.get('/api/me').json()['username'] == 'alice'
        assert second.get('/api/thread', params={'id': case_id}).json()['status'] == 'waiting_approval'


def test_api_rejects_forged_identity_and_bad_requests(client, sign_in):
    sign_in('alice')
    assert client.post('/api/run', json={'message': 'Track ORD-1002', 'customer_id': 'bob'}).status_code == 422
    assert client.post('/api/run', json=[]).status_code == 422
    assert client.post('/api/run', json={'message': ' x ' * 7000}).status_code == 413
    assert client.post('/api/run', data={'message': 'Track ORD-1002'}).status_code == 415
    assert client.get('/api/thread?id=not-a-uuid').status_code == 422

    cross_origin = {'Origin': 'http://localhost:1234'}
    assert client.post('/api/run', json={'message': 'Track ORD-1002'}, headers=cross_origin).status_code == 403
    assert client.post('/api/logout', headers=cross_origin).status_code == 403
    assert client.get('/api/me', headers={'Host': 'example.org'}).status_code == 400


def test_seed_can_be_repeated_without_changing_credentials(store, client, sign_in):
    seed_demo(store, 'a different local test password')
    sign_in('alice')
    with store.connect() as db:
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert db.execute('SELECT count(*) FROM orders').fetchone()[0] == 6
    attempt = client.post('/api/login', json={'username': 'alice', 'password': 'a different local test password'})
    assert attempt.status_code == 401
