"""Export staff-only run timings, workflow steps, and numerical usage."""

from .jobs import TERMINAL, public_run
from .provider_usage import COUNT_FIELDS
from .storage import CaseForbidden

NODES = frozenset({'triage', 'general', 'clarify', 'specialist', 'tools', 'review', 'prepare_return',
                   'cached_policy', 'release_policy', 'human_approval', 'execute_return', 'finalize', 'escalate'})
ROLE_FIELDS = ('role', 'prompt_version', 'input_tokens', 'input_limit', 'reserved_output_tokens',
               'count_method', 'evidence_bytes', 'omitted_history_turns')


def workflow_summary(state: dict) -> dict:
    """Project an explicit diagnostic allowlist with no case content or model verdict prose."""
    steps = [event for event in state.get('trace', []) if event['node'] in NODES][-64:]
    budgets = [{key: event['context_usage'][key] for key in ROLE_FIELDS if key in event['context_usage']}
               for event in steps if 'context_usage' in event]
    route = next((event['detail'] for event in steps if event['node'] == 'triage'
                  and isinstance(event['detail'], dict) and 'intent' in event['detail']), {})
    return {'status': state.get('status'), 'steps': [event['node'] for event in steps],
            'route': {key: route[key] for key in ('intent', 'method', 'missing_order_id') if key in route},
            'context_budgets': budgets,
            'policy_cache': state.get('knowledge_cache'),
            'policy_generation': state.get('knowledge_generation'),
            'policy_refresh_retries': state.get('knowledge_retries', 0)}


def export_trace(service, queue, actor, run_id: str) -> dict:
    """Return correlated observations only for a run in the caller's staff tenant."""
    if actor.role == 'customer':
        raise CaseForbidden('Trace exports are for staff.')
    row, _, events = queue.events(actor, run_id)
    with queue.store.connect() as db:
        calls = [dict(item) for item in db.execute(
            """SELECT attempt,operation,model,status,duration_ms,input_tokens,output_tokens,cached_input_tokens,
                      reasoning_tokens,counted_tokens,estimated_usd,at
               FROM provider_observations WHERE run_id=? ORDER BY id""", (run_id,),
        )]
    totals = {}
    for key in (*COUNT_FIELDS, 'estimated_usd'):
        known = [call[key] for call in calls if call[key] is not None]
        totals[key] = round(sum(known), 10) if known else None
    totals['call_count'] = len(calls)
    totals['estimated_calls'] = sum(call['estimated_usd'] is not None for call in calls)
    workflow = None
    if row['status'] in TERMINAL:
        state = service.snapshot(row['thread_id']).values
        if state.get('run_id') == run_id:
            workflow = workflow_summary(state)
    return {'schema_version': 1, 'request_id': row['request_id'], 'run': public_run(row),
            'events': events, 'case_checkpoint': workflow, 'provider_calls': calls, 'provider_totals': totals}
