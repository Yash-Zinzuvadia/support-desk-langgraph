"""Stream durable run transitions and a freshly authorized case view over SSE."""

import asyncio
import json
from time import monotonic

from .auth import SESSION_COOKIE
from .jobs import TERMINAL
from .storage import CaseNotFound
from .service import CaseStateConflict

STREAM_SECONDS = 25
POLL_SECONDS = 0.25
HEARTBEAT_SECONDS = 5


def parse_cursor(value: str | None, latest: int) -> int:
    """Accept only an event ID belonging to the visible run's sequence."""
    if value is None or value == '':
        return 0
    if not value.isascii() or not value.isdecimal() or len(value) > 10 or int(value) > latest:
        raise ValueError('Last-Event-ID is outside this run history.')
    return int(value)


def sse(event: str, payload: dict, sequence: int | None = None) -> str:
    """Encode one SSE frame with single-line JSON and an optional replay cursor."""
    identifier = f'id: {sequence}\n' if sequence is not None else ''
    return f'{identifier}event: {event}\ndata: {json.dumps(payload, separators=(",", ":"))}\n\n'


def final_case(state, actor, row) -> dict | None:
    """Deliver only the normal authorized answer for this run's current case."""
    thread = row['thread_id']
    before = state.queue.latest(thread)
    if before is None or before['id'] != row['id']:
        return None
    try:
        result = state.case_runs.inspect(actor, thread)
    except (CaseNotFound, CaseStateConflict):
        return None
    after = state.queue.latest(thread)
    if after is None or after['id'] != row['id']:
        return None
    keys = ('thread_id', 'status', 'answer', 'citations', 'return_id')
    return {key: result[key] for key in keys if key in result}


async def stream_run(request, run_id: str, actor, cursor: int):
    """Replay missed transitions and recheck the session on every bounded poll."""
    state = request.app.state
    token = request.cookies.get(SESSION_COOKIE)
    until = monotonic() + STREAM_SECONDS
    heartbeat = monotonic() + HEARTBEAT_SECONDS
    yield 'retry: 1000\n\n'
    while monotonic() < until and not await request.is_disconnected():
        current = await asyncio.to_thread(state.auth.authenticate, token)
        if current != actor:
            yield sse('access_ended', {})
            return
        try:
            row, latest, events = await asyncio.to_thread(state.queue.events, current, run_id, cursor)
        except CaseNotFound:
            yield sse('access_ended', {})
            return
        for item in events:
            cursor = item['sequence']
            yield sse('run', {**item, 'cancel_requested': bool(item['cancel_requested']),
                              'run_id': run_id, 'thread_id': row['thread_id'],
                              'deadline_at': row['deadline_at']}, cursor)
        if cursor == latest and row['status'] in TERMINAL:
            if await asyncio.to_thread(state.auth.authenticate, token) != actor:
                yield sse('access_ended', {})
                return
            answer = await asyncio.to_thread(final_case, state, current, row)
            if answer is not None:
                yield sse('case', answer)
            yield sse('done', {'run_id': run_id, 'status': row['status']})
            return
        if monotonic() >= heartbeat:
            yield ': keep-alive\n\n'
            heartbeat = monotonic() + HEARTBEAT_SECONDS
        await asyncio.sleep(POLL_SECONDS)
