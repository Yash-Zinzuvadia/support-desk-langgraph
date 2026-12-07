"""Verify authenticated replay, redacted usage, admission limits, and readiness."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from app import create_app
from conftest import await_status
from support.auth import Auth, SESSION_COOKIE
from support.jobs import RunQueue
from support.limits import Limits, RateLimited
from support.models import DemoBackend, GeminiBackend
from support.run_stream import stream_run
from support.service import SupportService
from support.worker import CaseRuns


def sign_in(client, username, password):
    """Replace the test client's session with a seeded account."""
    result = client.post('/api/login', json={'username': username, 'password': password})
    assert result.status_code == 200, result.text


def frames(response):
    """Decode the SSE frames returned by the test client."""
    assert response.status_code == 200, response.text
    result = []
    for frame in response.text.split('\n\n'):
        lines = dict(line.split(': ', 1) for line in frame.splitlines() if ': ' in line)
        if 'event' in lines:
            result.append((lines['event'], int(lines['id']) if 'id' in lines else None, json.loads(lines['data'])))
    return result


def start_and_wait(client, message, mode='demo'):
    """Submit one queued case through FastAPI and wait for a settled job."""
    response = client.post('/api/run', json={'message': message, 'mode': mode})
    assert response.status_code == 202, response.text
    run = response.json()
    assert await_status(client, run['run_id'])['status'] == 'completed'
    return run, response.headers['X-Request-ID']


def test_events_replay_and_final_case_are_scoped(store, tmp_path, demo_password):
    """Replay only missing run transitions and publish the usual authorized case answer."""
    with TestClient(create_app(store.path, tmp_path / 'checkpoint.sqlite'), base_url='http://127.0.0.1') as client:
        sign_in(client, 'alice', demo_password)
        run, _ = start_and_wait(client, 'Track ORD-1002 diagnostic-content-canary')
        url = f"/api/runs/{run['run_id']}/events"
        result = client.get(url)
        assert result.headers['content-type'].startswith('text/event-stream')
        assert result.headers['cache-control'] == 'no-store'
        all_frames = frames(result)
        transitions = [item for item in all_frames if item[0] == 'run']
        assert [(sequence, data['status']) for _, sequence, data in transitions] == [
            (1, 'queued'), (2, 'running'), (3, 'completed'),
        ]
        assert all_frames[-2][0] == 'case' and 'shipped' in all_frames[-2][2]['answer']
        assert all_frames[-1][0] == 'done'
        assert 'diagnostic-content-canary' not in result.text
        replayed = frames(client.get(url, headers={'Last-Event-ID': '2'}))
        assert [item[1] for item in replayed if item[0] == 'run'] == [3]
        assert [item[0] for item in frames(client.get(url, headers={'Last-Event-ID': '3'}))] == ['case', 'done']
        assert client.get(url, headers={'Last-Event-ID': '4'}).status_code == 400
        sign_in(client, 'bob', demo_password)
        assert client.get(url).status_code == 404
        sign_in(client, 'south-supervisor', demo_password)
        assert client.get(url).status_code == 404
        sign_in(client, 'agent', demo_password)
        assert frames(client.get(url))[-2][0] == 'case'
        client.post('/api/logout')
        assert client.get(url).status_code == 401


def test_open_event_stream_ends_after_session_revocation(store, actors, tmp_path, demo_password):
    """Recheck the cookie between events even on an already open connection."""
    service = SupportService(store, tmp_path / 'checkpoint.sqlite')
    queue = RunQueue(store)
    manager = CaseRuns(service, queue)
    auth = Auth(store)
    actor, token = auth.login('alice', demo_password)
    run = manager.start(actor, 'Track ORD-1002', 'demo', str(uuid4()))

    async def connected():
        """Represent an open but idle connection."""
        return False

    state = SimpleNamespace(auth=auth, queue=queue, case_runs=manager)
    request = SimpleNamespace(app=SimpleNamespace(state=state), cookies={SESSION_COOKIE: token}, is_disconnected=connected)

    async def exercise():
        """Read the first transition, revoke the session, and verify the close event."""
        stream = stream_run(request, run['run_id'], actors['alice'], 0)
        assert (await anext(stream)).startswith('retry:')
        assert 'queued' in await anext(stream)
        auth.logout(token)
        assert 'event: access_ended' in await anext(stream)
        assert [item async for item in stream] == []

    asyncio.run(exercise())


def test_older_run_stream_never_serves_a_newer_run_answer(store, tmp_path, demo_password):
    """Keep durable history while binding final answer delivery to the latest run."""
    with TestClient(create_app(store.path, tmp_path / 'checkpoint.sqlite'), base_url='http://127.0.0.1') as client:
        sign_in(client, 'alice', demo_password)
        first, _ = start_and_wait(client, 'I want a refund')
        case = client.get('/api/thread', params={'id': first['thread_id']}).json()
        reply = client.post('/api/follow-up', json={
            'thread_id': first['thread_id'], 'clarification_id': case['clarification']['clarification_id'],
            'message': 'ORD-1003',
        })
        assert reply.status_code == 202
        await_status(client, reply.json()['run_id'])
        historical = frames(client.get(f"/api/runs/{first['run_id']}/events"))
        assert 'case' not in [name for name, _, _ in historical]
        assert historical[-1][0] == 'done'


def test_stale_cached_answer_is_not_replayed_from_events(store, tmp_path, demo_password):
    """Read a fresh applicability check when reconnecting to a completed FAQ."""
    from support.ingestion import Ingestion

    with TestClient(create_app(store.path, tmp_path / 'checkpoint.sqlite'), base_url='http://127.0.0.1') as client:
        sign_in(client, 'alice', demo_password)
        run, _ = start_and_wait(client, 'How long does standard shipping take?')
        url = f"/api/runs/{run['run_id']}/events"
        assert 'five business days' in client.get(url).text
        Ingestion(store).withdraw('north', 'shipping')
        answer = frames(client.get(url, headers={'Last-Event-ID': '3'}))[-2][2]
        assert answer['status'] == 'requires_restart'
        assert 'five business days' not in answer['answer']


def test_login_and_submit_return_retry_after(store, tmp_path, demo_password):
    """Hold off new work before hashing or creating an orphan case."""
    limits = Limits(login_per_minute=2, runs_per_minute=1)
    with TestClient(create_app(store.path, tmp_path / 'checkpoint.sqlite', limits=limits),
                    base_url='http://127.0.0.1') as client:
        assert client.post('/api/login', json={'username': 'missing', 'password': 'wrong'}).status_code == 401
        sign_in(client, 'alice', demo_password)
        start_and_wait(client, 'Track ORD-1002')
        limited = client.post('/api/run', json={'message': 'Track ORD-1002'})
        assert limited.status_code == 429 and int(limited.headers['Retry-After']) > 0
        limited = client.post('/api/login', json={'username': 'alice', 'password': demo_password})
        assert limited.status_code == 429 and int(limited.headers['Retry-After']) > 0
        with store.connect() as db:
            assert db.execute('SELECT count(*) FROM cases').fetchone()[0] == 1
            assert db.execute('SELECT length(bucket) FROM login_windows').fetchone()[0] == 64


def test_concurrent_submissions_share_tenant_capacity(store, actors, tmp_path):
    """An SQLite transaction admits only one of two simultaneous tenant submissions."""
    service = SupportService(store, tmp_path / 'checkpoint.sqlite')
    queue = RunQueue(store, limits=Limits(active_per_tenant=1, active_per_actor=1))
    manager = CaseRuns(service, queue)

    def submit(name):
        """Return the accepted job or the shared admission-limit result."""
        try:
            return manager.start(actors[name], 'Track ORD-1002', 'demo', str(uuid4()))
        except RateLimited:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ['alice', 'bob']))
    assert sum(result is not None for result in results) == 1
    assert submit('carol') is not None
    with store.connect() as db:
        assert db.execute('SELECT count(*) FROM cases').fetchone()[0] == 2


def test_readiness_distinguishes_live_worker_and_seeded_application(store, tmp_path):
    """Check local services without requiring provider credentials."""
    app = create_app(tmp_path / 'unseeded.sqlite', tmp_path / 'empty-checkpoints.sqlite')
    with TestClient(app, base_url='http://127.0.0.1') as client:
        assert client.get('/health').status_code == 200
        pending = client.get('/ready')
        assert pending.status_code == 503
        assert not pending.json()['checks']['customer_seeded'] and pending.json()['checks']['checkpoints']
    assert not app.state.worker.thread.is_alive() and app.state.worker.lock.handle is None
    with TestClient(create_app(store.path, tmp_path / 'ready-checkpoints.sqlite'), base_url='http://127.0.0.1') as client:
        ready = client.get('/ready')
        assert ready.status_code == 200 and all(ready.json()['checks'].values())


class SimulatedGemini(GeminiBackend):
    """Exercise real metering with offline responses and synthetic Gemini counts."""

    def __init__(self):
        """Supply a deterministic countTokens response without credentials."""
        super().__init__()
        models = SimpleNamespace(count_tokens=lambda **_options: SimpleNamespace(total_tokens=100))
        self._model = SimpleNamespace(model='gemini-fixture', client=SimpleNamespace(models=models))
        self.demo = DemoBackend()

    @staticmethod
    def reported(message):
        """Attach fixed usage metadata including a cached and a reasoning subset."""
        message.usage_metadata = {'input_tokens': 40, 'output_tokens': 10, 'total_tokens': 50,
                                  'input_token_details': {'cache_read': 5}, 'output_token_details': {'reasoning': 2}}
        return SimpleNamespace(invoke=lambda *_args, **_kwargs: message)

    def specialist(self, context):
        """Return the usual offline tool calls through the usage boundary."""
        return self.called(self.reported(self.demo.specialist(context)), context)

    def review(self, context):
        """Observe a reviewer call and return its deterministic verdict."""
        self.called(self.reported(AIMessage(content='private reviewer canary')), context)
        return self.demo.review(context)


def test_staff_trace_correlates_reported_usage_and_excludes_content(store, tmp_path, demo_password, monkeypatch):
    """Separate metered calls from context counts and redact secrets and business content."""
    monkeypatch.setenv('SUPPORT_CHAT_INPUT_USD_PER_MILLION', '1')
    monkeypatch.setenv('SUPPORT_CHAT_CACHED_USD_PER_MILLION', '.2')
    monkeypatch.setenv('SUPPORT_CHAT_OUTPUT_USD_PER_MILLION', '2')
    app = create_app(store.path, tmp_path / 'checkpoints.sqlite', lambda _mode: SimulatedGemini())
    with TestClient(app, base_url='http://127.0.0.1') as client:
        sign_in(client, 'alice', demo_password)
        run, request_id = start_and_wait(client, 'Track ORD-1002', 'gemini')
        url = f"/api/runs/{run['run_id']}/trace"
        assert client.get(url).status_code == 403
        sign_in(client, 'south-supervisor', demo_password)
        assert client.get(url).status_code == 404
        sign_in(client, 'agent', demo_password)
        output = client.get(url)
        assert output.status_code == 200, output.text
        trace = output.json()
        assert trace['request_id'] == request_id and trace['case_checkpoint']['route']['intent'] == 'tracking'
        totals = trace['provider_totals']
        assert totals['call_count'] == 6 and totals['estimated_calls'] == 3
        assert totals['input_tokens'] == 120 and totals['output_tokens'] == 30 and totals['reasoning_tokens'] == 6
        assert totals['counted_tokens'] == 300 and totals['estimated_usd'] == 0.000168
        assert all(canary not in output.text for canary in ('ORD-1002', 'Keyboard', 'private reviewer canary', demo_password))
