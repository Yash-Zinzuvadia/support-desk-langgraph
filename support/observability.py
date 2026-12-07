"""Emit content-free request and queue events to the local server terminal."""

import json
import logging
from datetime import datetime, timezone

logger = logging.getLogger('support.requests')
worker_logger = logging.getLogger('support.worker')


def configure_request_logging() -> None:
    """Show request events on stderr when the local server is run directly."""
    for target in (logger, worker_logger):
        if not target.handlers:
            target.addHandler(logging.StreamHandler())
        target.setLevel(logging.INFO)
        target.propagate = False


def log_request(request_id: str, route: str, method: str, status: int,
                duration_ms: float, case_id: str | None = None, run_id: str | None = None) -> None:
    """Record joinable IDs and timing without request bodies or query strings."""
    event = {'event': 'http_request', 'at': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
             'request_id': request_id, 'route': route,
             'method': method, 'status': status, 'duration_ms': round(duration_ms, 2)}
    if case_id:
        event['case_id'] = case_id
    if run_id:
        event['run_id'] = run_id
    logger.info(json.dumps(event, separators=(',', ':')))


def log_worker(event: str, run: dict | None = None, *, request_id=None, level='info') -> None:
    """Record only safe queue metadata and its originating HTTP request ID."""
    data = {'event': event, 'at': datetime.now(timezone.utc).isoformat(timespec='milliseconds')}
    if run is not None:
        data.update({key: run[key] for key in ('run_id', 'status', 'attempts', 'reason', 'queue_wait_ms')})
        data.update(case_id=run['thread_id'], request_id=request_id)
    worker_logger.log(logging.ERROR if level == 'error' else logging.INFO, json.dumps(data, separators=(',', ':')))


def log_provider(run, counts: dict) -> None:
    """Emit only derived latency, usage, and correlation fields."""
    data = {'event': 'provider_call', 'at': datetime.now(timezone.utc).isoformat(timespec='milliseconds'),
            'run_id': run['id'], 'case_id': run['thread_id'], 'request_id': run['request_id'],
            'attempt': run['attempts'], **counts}
    worker_logger.info(json.dumps(data, separators=(',', ':')))
