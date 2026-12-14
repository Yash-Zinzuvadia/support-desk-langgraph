"""FastAPI entry point for Retail Operations Intelligence."""

import argparse
import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from threading import BoundedSemaphore
from time import perf_counter
from typing import Literal
from uuid import UUID, uuid4

import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from support.analytics import AnalyticsQuestion, run_report
from support.auth import Auth, SESSION_COOKIE, SESSION_SECONDS
from support.embeddings import EmbeddingError
from support.jobs import RunQueue
from support.limits import Limits, RateLimited
from support.observability import configure_request_logging, log_request, log_worker
from support.schemas import HumanDecision
from support.service import CaseStateConflict, InvalidCaseRequest, SupportService
from support.run_stream import parse_cursor, stream_run
from support.run_trace import export_trace
from support.storage import SCHEMA_VERSION, Actor, CaseForbidden, CaseNotFound, SupportStore
from support.worker import BackgroundWorker, CaseRuns
from support.warehouse import WarehouseUnavailable

ROOT = Path(__file__).resolve().parent
JSON_POSTS = {'/api/login', '/api/run', '/api/resume', '/api/follow-up', '/api/analytics/returns'}
load_dotenv(ROOT / '.env')


class Input(BaseModel):
    """Reject fields outside the public request contract."""

    model_config = ConfigDict(extra='forbid')


class Login(Input):
    """Credentials submitted to the local API."""

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class Run(Input):
    """A customer's initial message and selected backend mode."""

    message: str = Field(min_length=1, max_length=2000)
    mode: Literal['demo', 'gemini'] = 'demo'


class AnalyticsRequest(Input):
    question: str = Field(min_length=1, max_length=500)
    provider: Literal['fixture', 'gemini'] = 'fixture'


class Resume(Input):
    """A case ID and the decision supplied by a supervisor."""

    thread_id: UUID
    decision: HumanDecision


class FollowUp(Input):
    """A customer reply to the currently pending clarification."""

    thread_id: UUID
    clarification_id: UUID
    message: str = Field(min_length=1, max_length=2000)


def application_db_path() -> Path:
    """Resolve the application database path from local configuration."""
    return Path(os.getenv('SUPPORT_DB', ROOT / 'data/support.sqlite'))


def current_actor(request: Request) -> Actor:
    """Resolve the signed-in actor from the server-side session."""
    actor = request.app.state.auth.authenticate(request.cookies.get(SESSION_COOKIE))
    if actor is None:
        raise HTTPException(401, 'Sign in to continue.')
    return actor


def public_actor(actor: Actor) -> dict:
    """Expose the account fields required by the UI."""
    return {'username': actor.username, 'role': actor.role, 'tenant': actor.tenant_id}


def create_app(db_path=None, checkpoint_db=None, backend_factory=None, *, deadline_seconds=None, limits=None) -> FastAPI:
    """Register the API and one local worker over application and checkpoint SQLite."""
    store = SupportStore(db_path or application_db_path())
    checkpoints = checkpoint_db or os.getenv('CHECKPOINT_DB', ROOT / 'data/checkpoints.sqlite')
    report_slots = BoundedSemaphore(4)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Initialize storage and authentication before accepting requests."""
        app.state.service = SupportService(store, checkpoints, backend_factory)
        store.initialize()
        app.state.service.snapshot(str(UUID(int=0)))
        app.state.auth = Auth(store)
        deadline = deadline_seconds if deadline_seconds is not None else int(os.getenv('SUPPORT_RUN_DEADLINE_SECONDS', '120'))
        app.state.limits = limits or Limits.from_env()
        app.state.queue = RunQueue(store, deadline_seconds=deadline, limits=app.state.limits)
        app.state.case_runs = CaseRuns(app.state.service, app.state.queue)
        app.state.worker = BackgroundWorker(app.state.service, app.state.queue)
        app.state.worker.start()
        try:
            yield
        finally:
            await asyncio.to_thread(app.state.worker.stop)

    app = FastAPI(title='Retail Operations Intelligence', lifespan=lifespan)

    @app.middleware('http')
    async def request_boundary(request: Request, call_next):
        """Limit JSON bodies and reject cross-origin writes."""
        if request.method == 'POST':
            origin = request.headers.get('origin')
            expected_origin = f'{request.url.scheme}://{request.headers["host"]}'
            if origin is not None and origin != expected_origin:
                return JSONResponse({'detail': 'Cross-origin requests are disabled.'}, 403, headers={'Cache-Control': 'no-store'})
            if request.url.path.rstrip('/') in JSON_POSTS:
                content_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
                if content_type != 'application/json':
                    return JSONResponse({'detail': 'Use application/json.'}, 415, headers={'Cache-Control': 'no-store'})
                length = request.headers.get('content-length', '')
                if (request.headers.get('transfer-encoding') or not length.isascii()
                        or not length.isdecimal() or len(length) > 5 or not 0 < int(length) <= 16000):
                    return JSONResponse({'detail': 'Send a JSON body of 1 to 16000 bytes.'}, 413,
                                        headers={'Cache-Control': 'no-store'})
        response = await call_next(request)
        if request.url.path.startswith('/api/'):
            response.headers['Cache-Control'] = 'no-store'
        return response

    @app.middleware('http')
    async def request_observability(request: Request, call_next):
        """Return a server-generated request ID and log safe routing metadata."""
        request_id = str(uuid4())
        request.state.request_id = request_id
        started = perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers['X-Request-ID'] = request_id
            return response
        finally:
            route = getattr(request.scope.get('route'), 'path', 'unmatched')
            method = request.method if request.method in {'GET', 'POST', 'HEAD', 'OPTIONS'} else 'OTHER'
            log_request(request_id, route, method, status, (perf_counter() - started) * 1000,
                        getattr(request.state, 'case_id', None), getattr(request.state, 'run_id', None))

    def case_response(request: Request, result: dict) -> dict:
        """Link a successful authorized operation to its case in request logs."""
        request.state.case_id = result['thread_id']
        request.state.run_id = result.get('run_id')
        return result

    def available_worker(request: Request):
        """Reject new submissions if the local worker has stopped."""
        if not request.app.state.worker.thread.is_alive():
            raise HTTPException(503, 'The background worker is unavailable. Restart the local server.')

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'])

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request: Request, _error: RequestValidationError):
        """Return validation errors without echoing input or credentials."""
        return JSONResponse({'detail': 'Invalid request or decision schema.'}, 422)

    @app.exception_handler(CaseNotFound)
    async def missing_case(_request: Request, error: CaseNotFound):
        """Give missing and inaccessible cases the same public response."""
        return JSONResponse({'detail': str(error)}, 404)

    @app.exception_handler(CaseForbidden)
    async def forbidden(_request: Request, error: CaseForbidden):
        """Report that the signed-in role cannot perform an operation."""
        return JSONResponse({'detail': str(error)}, 403)

    @app.exception_handler(CaseStateConflict)
    async def unavailable(_request: Request, error: CaseStateConflict):
        """Report a stale or inapplicable case operation."""
        return JSONResponse({'detail': str(error)}, 409)

    @app.exception_handler(InvalidCaseRequest)
    async def invalid_case(_request: Request, error: InvalidCaseRequest):
        """Report a domain-specific input validation error."""
        return JSONResponse({'detail': str(error)}, 400)

    @app.exception_handler(RateLimited)
    async def admission_limit(_request: Request, error: RateLimited):
        """Expose a retry hint without account existence or queue contents."""
        return JSONResponse({'detail': str(error)}, 429, headers={'Retry-After': str(error.retry_after)})

    @app.get('/', response_class=FileResponse)
    def index():
        """Serve the browser interface."""
        return FileResponse(ROOT / 'index.html', media_type='text/html')

    @app.post('/api/analytics/returns')
    def return_analytics(payload: AnalyticsRequest, actor: Actor = Depends(current_actor)):
        """Run a bounded read-only report in the authenticated staff member's tenant."""
        if actor.role not in {'agent', 'supervisor'}:
            raise HTTPException(403, 'Sign in as staff to run retail analytics.')
        if not report_slots.acquire(blocking=False):
            raise RateLimited('All retail report slots are in use. Try again shortly.', 2)
        try:
            return run_report(actor.tenant_id, payload.question, payload.provider)
        except AnalyticsQuestion as error:
            raise HTTPException(422, str(error)) from None
        except (WarehouseUnavailable, EmbeddingError) as error:
            raise HTTPException(503, str(error)) from None
        finally:
            report_slots.release()

    @app.get('/health')
    def health(request: Request):
        """Report whether the local worker is available to claim new jobs."""
        available_worker(request)
        return {'status': 'ok'}

    @app.get('/ready')
    def readiness(request: Request):
        """Check local databases and demo setup without contacting a provider."""
        state = request.app.state
        checks = {'worker': state.worker.thread.is_alive(), 'application_db': False,
                  'checkpoints': False, 'customer_seeded': False}
        try:
            with store.connect() as db:
                checks['application_db'] = db.execute('PRAGMA user_version').fetchone()[0] == SCHEMA_VERSION
                checks['customer_seeded'] = db.execute("SELECT 1 FROM users WHERE role='customer' LIMIT 1").fetchone() is not None
            with state.service.checkpointer() as saver:
                checks['checkpoints'] = saver.conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('checkpoints','writes')",
                ).fetchone()[0] == 2
        except sqlite3.Error:
            pass
        ready = all(checks.values())
        return JSONResponse({'status': 'ready' if ready else 'not_ready', 'checks': checks},
                            status_code=200 if ready else 503, headers={'Cache-Control': 'no-store'})

    @app.post('/api/login')
    def login(payload: Login, request: Request, response: Response):
        """Verify credentials and replace the browser's session cookie."""
        auth = request.app.state.auth
        request.app.state.limits.login(store, request.client.host if request.client else 'local')
        session = auth.login(payload.username, payload.password)
        if session is None:
            raise HTTPException(401, 'Invalid username or password.')
        actor, token = session
        auth.logout(request.cookies.get(SESSION_COOKIE))
        # The CLI and browser use the same cookie. This server binds to loopback HTTP.
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite='strict')
        return public_actor(actor)

    @app.get('/api/me')
    def me(actor: Actor = Depends(current_actor)):
        """Return the identity of the current account."""
        return public_actor(actor)

    @app.post('/api/logout', status_code=204)
    def logout(request: Request, response: Response):
        """Revoke the session and clear the cookie."""
        request.app.state.auth.logout(request.cookies.get(SESSION_COOKIE))
        response.delete_cookie(SESSION_COOKIE, httponly=True, samesite='strict')

    @app.post('/api/run', status_code=202)
    def run(payload: Run, request: Request, actor: Actor = Depends(current_actor)):
        """Commit an authorized customer case and run before returning its ID."""
        available_worker(request)
        result = request.app.state.case_runs.start(actor, payload.message, payload.mode, request.state.request_id)
        return case_response(request, result)

    @app.get('/api/thread')
    def inspect(id: UUID, request: Request, actor: Actor = Depends(current_actor)):
        """Load a case view with fields appropriate for the signed-in role."""
        return case_response(request, request.app.state.case_runs.inspect(actor, str(id)))

    @app.post('/api/follow-up', status_code=202)
    def follow_up(payload: FollowUp, request: Request, actor: Actor = Depends(current_actor)):
        """Queue a customer reply to the pending question on the same case."""
        available_worker(request)
        result = request.app.state.case_runs.resume(
            actor, str(payload.thread_id), 'clarify', payload.message, request.state.request_id,
            clarification_id=str(payload.clarification_id),
        )
        return case_response(request, result)

    @app.post('/api/resume', status_code=202)
    def resume(payload: Resume, request: Request, actor: Actor = Depends(current_actor)):
        """Queue a supervisor decision on a pending return approval."""
        available_worker(request)
        result = request.app.state.case_runs.resume(
            actor, str(payload.thread_id), 'human_approval', payload.decision, request.state.request_id,
        )
        return case_response(request, result)

    @app.get('/api/runs/{run_id}')
    def run_status(run_id: UUID, request: Request, actor: Actor = Depends(current_actor)):
        """Read the current queue state of a visible run."""
        return case_response(request, request.app.state.queue.get(actor, str(run_id)))

    @app.get('/api/runs/{run_id}/events')
    def run_events(run_id: UUID, request: Request, actor: Actor = Depends(current_actor)):
        """Authorize replay before opening an event stream for this run."""
        row, latest, _ = request.app.state.queue.events(actor, str(run_id))
        try:
            cursor = parse_cursor(request.headers.get('Last-Event-ID'), latest)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        case_response(request, {'thread_id': row['thread_id'], 'run_id': row['id']})
        return StreamingResponse(stream_run(request, str(run_id), actor, cursor), media_type='text/event-stream',
                                 headers={'X-Accel-Buffering': 'no'})

    @app.get('/api/runs/{run_id}/trace')
    def run_trace(run_id: UUID, request: Request, actor: Actor = Depends(current_actor)):
        """Export a staff-only run trace with explicit safe fields."""
        state = request.app.state
        trace = export_trace(state.service, state.queue, actor, str(run_id))
        case_response(request, trace['run'])
        return trace

    @app.post('/api/runs/{run_id}/cancel')
    def cancel_run(run_id: UUID, request: Request, actor: Actor = Depends(current_actor)):
        """Cancel waiting work or request cancellation of running work."""
        result = request.app.state.queue.cancel(actor, str(run_id))
        log_worker('run_cancel_response', result, request_id=request.state.request_id)
        return case_response(request, result)

    @app.get('/api/queue')
    def queue_status(request: Request, actor: Actor = Depends(current_actor)):
        """Report staff-only queue metrics for this tenant."""
        return {**request.app.state.queue.metrics(actor), 'worker_online': request.app.state.worker.thread.is_alive()}

    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--host', choices=['127.0.0.1', '0.0.0.0'], default='127.0.0.1')
    args = parser.parse_args()
    configure_request_logging()
    uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=False, access_log=False)
