"""Exercise durable queue claims, replay, retries, deadlines, and monitoring."""

import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai.errors import ClientError

from app import create_app
from conftest import await_status
from support import jobs
from support.context import build_triage_context
from support.graph import initial_state
from support.jobs import RunQueue
from support.models import DemoBackend, GeminiBackend, invoke_provider
from support.run_errors import RetryableProviderError
from support.service import CaseStateConflict, SupportService
from support.worker import BackgroundWorker, CaseRuns, WorkerLock


@pytest.fixture
def runtime(store, tmp_path):
    """Build an isolated queue and graph service without an automatic worker."""
    service = SupportService(store, tmp_path / 'checkpoints.sqlite')
    queue = RunQueue(store)
    return service, queue, CaseRuns(service, queue)


def submit(manager, actor, message='Track ORD-1002'):
    """Create a demo job with a unique originating request ID."""
    return manager.start(actor, message, 'demo', str(uuid4()))


def login(client, name, password):
    """Switch the HTTP client to a seeded account."""
    response = client.post('/api/login', json={'username': name, 'password': password})
    assert response.status_code == 200, response.text


def wait_for_run(queue, actor, run_id):
    """Wait for this test's worker and return its final job status."""
    stop = time.monotonic() + 10
    while time.monotonic() < stop:
        result = queue.get(actor, run_id)
        if result['status'] in jobs.TERMINAL:
            return result
        time.sleep(0.03)
    pytest.fail('The local run did not settle.')


def test_pending_human_question_releases_worker(runtime, actors):
    """One waiting case must leave the execution slot free for another."""
    service, queue, manager = runtime
    alice = actors['alice']
    first = submit(manager, alice, 'Return ORD-1001')
    next_run = submit(manager, alice)
    worker = BackgroundWorker(service, queue)
    worker.start()
    try:
        assert wait_for_run(queue, alice, first['run_id'])['status'] == 'completed'
        assert wait_for_run(queue, alice, next_run['run_id'])['status'] == 'completed'
        assert manager.inspect(alice, first['thread_id'])['status'] == 'waiting_approval'
        assert 'shipped' in manager.inspect(alice, next_run['thread_id'])['answer']
    finally:
        worker.stop()


def test_only_one_duplicate_resume_can_enqueue(runtime, actors):
    """Two simultaneous continuation requests must not create two active runs."""
    service, queue, manager = runtime
    first = service.start(actors['alice'], 'I want a refund')
    thread_id = first['thread_id']
    question = first['clarification']['clarification_id']

    def send_reply():
        """Try to enqueue the same answer and classify a rejected duplicate."""
        try:
            return manager.resume(actors['alice'], thread_id, 'clarify', 'ORD-1001', str(uuid4()),
                                  clarification_id=question)['status']
        except CaseStateConflict:
            return 'conflict'

    with ThreadPoolExecutor(max_workers=2) as threads:
        outcomes = [threads.submit(send_reply) for _ in range(2)]
    assert sorted(future.result() for future in outcomes) == ['conflict', 'queued']
    assert queue.latest(thread_id)['status'] == 'queued'


def test_api_submission_and_monitoring_during_a_model_call(store, tmp_path, demo_password):
    """Read status and cancel without waiting for the in-flight model call."""
    entered, release = Event(), Event()

    class WaitingModel(DemoBackend):
        """Hold an offline specialist call open under test control."""

        def specialist(self, context):
            """Block until the test has requested cancellation."""
            entered.set()
            if not release.wait(8):
                raise AssertionError('Test did not release the specialist.')
            return super().specialist(context)

    app = create_app(store.path, tmp_path / 'checkpoints.sqlite', lambda _mode: WaitingModel())
    with TestClient(app, base_url='http://127.0.0.1') as client:
        try:
            login(client, 'alice', demo_password)
            accepted = client.post('/api/run', json={'message': 'Track ORD-1002'})
            assert accepted.status_code == 202
            run = accepted.json()
            assert entered.wait(5)
            path = '/api/runs/' + run['run_id']
            assert client.get(path).json()['status'] == 'running'
            assert 'shipped' not in client.get('/api/thread', params={'id': run['thread_id']}).json()['answer']
            assert client.get('/api/queue').status_code == 403
            login(client, 'south-supervisor', demo_password)
            assert client.get(path).status_code == 404
            assert client.post(path + '/cancel').status_code == 404
            assert client.get('/api/queue').json()['counts']['running'] == 0
            login(client, 'agent', demo_password)
            assert client.get('/api/queue').json()['counts']['running'] == 1
            assert client.post(path + '/cancel').status_code == 403
            login(client, 'alice', demo_password)
            assert client.post(path + '/cancel').json()['cancel_requested'] is True
            release.set()
            assert await_status(client, run['run_id'])['status'] == 'cancelled'
            case = client.get('/api/thread', params={'id': run['thread_id']}).json()
            assert case['status'] == 'cancelled' and 'shipped' not in case['answer']
        finally:
            release.set()


def test_queued_cancel_and_expiry_are_never_claimed(runtime, actors, monkeypatch):
    """Stop invalid waiting jobs before any graph work can run."""
    _, queue, manager = runtime
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(jobs, 'time', SimpleNamespace(time=lambda: clock.now))
    alice = actors['alice']
    cancelled = submit(manager, alice)
    expired = submit(manager, alice)
    assert queue.cancel(alice, cancelled['run_id'])['status'] == 'cancelled'
    clock.now += queue.deadline_seconds + 1
    assert queue.claim() is None
    result = queue.get(alice, expired['run_id'])
    assert result['status'] == 'expired' and result['attempts'] == 0


def test_running_deadline_discards_the_late_result(runtime, actors, monkeypatch):
    """Keep a provider response private when it arrives after the run deadline."""
    service, queue, manager = runtime
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(jobs, 'time', SimpleNamespace(time=lambda: clock.now))

    class LateReview(DemoBackend):
        """Simulate the model responding after the persisted deadline."""

        def review(self, context):
            """Move past the job deadline before handing back a review."""
            clock.now += queue.deadline_seconds + 1
            return super().review(context)

    service.backend_factory = lambda _mode: LateReview()
    alice = actors['alice']
    run = submit(manager, alice)
    worker = BackgroundWorker(service, queue)
    worker.start()
    try:
        assert wait_for_run(queue, alice, run['run_id'])['status'] == 'expired'
        assert manager.inspect(alice, run['thread_id'])['status'] == 'expired'
    finally:
        worker.stop()


@pytest.mark.parametrize('always_fail', [False, True])
def test_transient_model_retry_keeps_completed_tool_steps(runtime, actors, always_fail):
    """Retry only the unfinished reviewer and stop at the persisted attempt limit."""
    service, queue, manager = runtime

    class FlakyReview(DemoBackend):
        """Fail during review after valid order evidence was already saved."""

        def __init__(self):
            """Count calls across worker attempts."""
            self.specialist_calls = 0
            self.review_calls = 0

        def specialist(self, context):
            """Record whether completed tool steps are replayed."""
            self.specialist_calls += 1
            return super().specialist(context)

        def review(self, context):
            """Throttle once or on every attempt, depending on the test."""
            self.review_calls += 1
            if always_fail or self.review_calls == 1:
                raise RetryableProviderError('provider_throttled')
            return super().review(context)

    backend = FlakyReview()
    service.backend_factory = lambda _mode: backend
    run = submit(manager, actors['alice'])
    worker = BackgroundWorker(service, queue, retry_base=0)
    worker.start()
    try:
        result = wait_for_run(queue, actors['alice'], run['run_id'])
        assert result['status'] == ('failed' if always_fail else 'completed')
        assert result['attempts'] == (3 if always_fail else 2)
        assert result['reason'] == ('retry_limit' if always_fail else None)
        assert backend.specialist_calls == 2 and backend.review_calls == result['attempts']
    finally:
        worker.stop()


@pytest.mark.parametrize(('error', 'reason', 'wrapped'), [
    (httpx.ReadTimeout('unpublished details'), 'provider_timeout', False),
    (ClientError(429, {'error': {'message': 'unpublished details'}}), 'provider_throttled', True),
])
def test_provider_error_classification_excludes_raw_message(error, reason, wrapped):
    """Verify actual timeout and Google API error types map to safe reason codes."""
    class FailingProvider:
        """Expose a model adapter call that raises a selected transport error."""

        def invoke(self, *_args, **_kwargs):
            """Raise the test failure before any model output is available."""
            if wrapped:
                raise RuntimeError('LangChain wrapped the SDK failure.') from error
            raise error

    with pytest.raises(RetryableProviderError, match=reason) as caught:
        invoke_provider(FailingProvider(), build_triage_context(initial_state('Track ORD-1002')))
    assert str(caught.value) == reason


def test_live_count_adapter_has_one_bounded_sdk_attempt():
    """Verify the SDK options without sending a network request."""
    def count_tokens(*, model, contents, config):
        """Inspect the deadline and retry options on the actual SDK schema."""
        assert model == 'test-model' and contents == 'example input'
        assert config.http_options.timeout == 15000
        assert config.http_options.retry_options.attempts == 1
        return SimpleNamespace(total_tokens=3)

    adapter = GeminiBackend()
    adapter._model = SimpleNamespace(model='test-model', client=SimpleNamespace(
        models=SimpleNamespace(count_tokens=count_tokens),
    ))
    assert adapter.count_context_tokens('example input') == 3


@pytest.mark.parametrize('after_checkpoint', [False, True])
def test_fresh_process_recovers_lost_claim_and_saved_completion(runtime, actors, after_checkpoint):
    """Exit a worker process mid-job and reconcile using its durable markers."""
    service, queue, manager = runtime
    alice = actors['alice']
    previous_case = service.start(alice, 'Track my order')
    run = manager.resume(alice, previous_case['thread_id'], 'clarify', 'I forgot', str(uuid4()),
                         clarification_id=previous_case['clarification']['clarification_id'])
    child_code = """
import os, sys
from support.jobs import RunQueue
from support.service import SupportService
from support.storage import SupportStore
from support.worker import WorkerLock
store = SupportStore(sys.argv[1])
lock = WorkerLock(store.path)
lock.acquire()
job = RunQueue(store).claim()
assert job is not None
if sys.argv[3] == '1':
    SupportService(store, sys.argv[2]).execute_run(job, lambda: None)
os._exit(23)
"""
    crashed = subprocess.run([sys.executable, '-B', '-c', child_code, str(service.store.path),
                              str(service.checkpoint_db), str(int(after_checkpoint))], check=False, timeout=20)
    assert crashed.returncode == 23
    assert queue.get(alice, run['run_id'])['status'] == 'running'
    worker = BackgroundWorker(service, queue)
    worker.start()
    try:
        recovered = wait_for_run(queue, alice, run['run_id'])
        assert recovered['status'] == 'completed'
        assert recovered['attempts'] == (1 if after_checkpoint else 2)
        if after_checkpoint:
            assert recovered['reason'] == 'checkpoint_reconciled'
        state = service.snapshot(run['thread_id']).values
        assert state['followups'] == 1
        assert manager.inspect(alice, run['thread_id'])['status'] == 'waiting_clarification'
    finally:
        worker.stop()


def test_worker_lock_blocks_another_process(runtime):
    """Refuse an overlapping lock and leave exclusive work with the owner."""
    service, _, _ = runtime
    lock = WorkerLock(service.store.path)
    lock.acquire()
    try:
        child_code = """
import sys
from pathlib import Path
from support.worker import WorkerLock
try:
    WorkerLock(Path(sys.argv[1])).acquire()
except RuntimeError:
    sys.exit(24)
"""
        result = subprocess.run([sys.executable, '-B', '-c', child_code, str(service.store.path)],
                                check=False, timeout=20)
        assert result.returncode == 24
    finally:
        lock.release()


def test_schema_migration_preserves_existing_cases(runtime, actors):
    """Upgrade an earlier instance in place and keep its saved workflow usable."""
    service, _, manager = runtime
    case = service.start(actors['alice'], 'Track my order')
    with service.store.connect() as db:
        db.execute('DROP TABLE runs')
        db.execute('PRAGMA user_version=1')
    service.store.initialize()
    with service.store.connect() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 6
        assert db.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
    assert manager.inspect(actors['alice'], case['thread_id'])['status'] == 'waiting_clarification'
