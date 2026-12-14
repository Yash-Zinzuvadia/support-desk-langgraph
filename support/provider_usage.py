"""Record provider-reported counts and estimate spend from operator-supplied rates."""

import math
import os
import re
import sqlite3
import time
from time import perf_counter

from .observability import log_provider, log_worker

COUNT_FIELDS = ('input_tokens', 'output_tokens', 'cached_input_tokens', 'reasoning_tokens', 'counted_tokens')


def token_count(value):
    """Accept nonnegative integer counts and leave missing metadata unknown."""
    return value if type(value) is int and 0 <= value <= 10_000_000 else None


def chat_counts(result) -> dict:
    """Read only numerical SDK usage metadata from the chat result or its raw message."""
    message = result.get('raw') if isinstance(result, dict) else result
    usage = getattr(message, 'usage_metadata', None) or {}
    return {'input_tokens': usage.get('input_tokens'), 'output_tokens': usage.get('output_tokens'),
            'cached_input_tokens': (usage.get('input_token_details') or {}).get('cache_read'),
            'reasoning_tokens': (usage.get('output_token_details') or {}).get('reasoning')}


def embedding_counts(result) -> dict:
    """Read Gemini's reported embedding token count when the response includes it."""
    usage = getattr(result, 'usage_metadata', None)
    total = token_count(getattr(usage, 'prompt_token_count', None))
    if total is None:
        parts = [token_count(getattr(getattr(item, 'statistics', None), 'token_count', None))
                 for item in result.embeddings or []]
        total = sum(parts) if parts and all(count is not None for count in parts) else None
    return {'input_tokens': total}


def rate(name: str) -> float | None:
    """Treat absent or invalid per-million USD rates as unavailable."""
    try:
        value = float(os.getenv(name, ''))
        return value if math.isfinite(value) and 0 <= value <= 10_000 else None
    except ValueError:
        return None


def estimate(event: dict) -> float | None:
    """Estimate inference spend from reported tokens, leaving unknown cost unset."""
    used = event['input_tokens']
    if event['status'] != 'ok' or used is None:
        return None
    if event['operation'] in {'embedding_query', 'embedding_index'}:
        price = rate('SUPPORT_EMBED_INPUT_USD_PER_MILLION')
        return round(used * price / 1_000_000, 10) if price is not None else None
    output = event['output_tokens']
    input_rate = rate('SUPPORT_CHAT_INPUT_USD_PER_MILLION')
    output_rate = rate('SUPPORT_CHAT_OUTPUT_USD_PER_MILLION')
    if output is None or input_rate is None or output_rate is None:
        return None
    cached = min(used, event['cached_input_tokens'] or 0)
    cache_rate = rate('SUPPORT_CHAT_CACHED_USD_PER_MILLION')
    total = (used - cached) * input_rate + cached * (input_rate if cache_rate is None else cache_rate) + output * output_rate
    return round(total / 1_000_000, 10)


def observe_call(callback, operation: str, model: str, call, counts, *, count_missing_input=None):
    """Measure one provider call without copying its input, output, or exceptions."""
    if callback is None:
        return call()
    started = perf_counter()
    status = 'error'
    reported = {}
    try:
        result = call()
        reported = counts(result)
        status = 'ok'
        return result
    finally:
        model = str(model).removeprefix('models/')
        event = {'operation': operation, 'model': model if re.fullmatch(r'gemini-[a-zA-Z0-9_.-]{1,80}', model) else 'gemini',
                 'status': status, 'duration_ms': round((perf_counter() - started) * 1000, 2)}
        event.update({name: token_count(reported.get(name)) for name in COUNT_FIELDS})
        event['input_token_source'] = 'response' if event['input_tokens'] is not None else None
        if status == 'ok' and event['input_tokens'] is None and count_missing_input is not None:
            meter_started = perf_counter()
            event['input_tokens'] = token_count(count_missing_input())
            event['token_count_ms'] = (perf_counter() - meter_started) * 1000
            if event['input_tokens'] is not None:
                event['input_token_source'] = 'count_tokens'
        callback({**event, 'estimated_usd': estimate(event)})


class RunObservations:
    """Keep provider metrics durable across attempts and separate from graph messages."""

    def __init__(self, store, run):
        """Bind all observations to the server-selected run and claim attempt."""
        self.store = store
        self.run = run

    def record(self, event: dict):
        """Save numerical telemetry without allowing a SQLite logging failure to change the answer."""
        try:
            with self.store.connect() as db:
                db.execute(
                    """INSERT INTO provider_observations
                       (run_id,attempt,operation,model,status,duration_ms,input_tokens,output_tokens,
                        cached_input_tokens,reasoning_tokens,counted_tokens,estimated_usd,at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (self.run['id'], self.run['attempts'], event['operation'], event['model'],
                     event['status'], event['duration_ms'], *(event[name] for name in COUNT_FIELDS),
                     event['estimated_usd'], time.time()),
                )
        except sqlite3.Error:
            log_worker('provider_metrics_write_failed', level='error')
        log_provider(self.run, event)
