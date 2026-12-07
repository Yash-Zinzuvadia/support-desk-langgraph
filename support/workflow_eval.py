"""Score labeled support cases through the real local queue and workflow."""

import argparse
import json
import os
from dataclasses import dataclass
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

from dotenv import load_dotenv

from .jobs import RunQueue, TERMINAL
from .knowledge_answers import KB_TOOL
from .run_trace import export_trace
from .seed import seed_demo
from .service import SupportService
from .storage import SupportStore
from .worker import BackgroundWorker, CaseRuns


@dataclass(frozen=True)
class Scenario:
    """Describe an expected route, evidence, workflow result, and review outcome."""

    label: str
    request: str
    intent: str
    tools: frozenset[str]
    status: str
    answer_contains: str
    citation: str | None = None
    review: bool | None = None


RETURN_TOOLS = frozenset({'get_order', 'get_return_policy', 'check_return_eligibility', KB_TOOL})
SEARCH = frozenset({KB_TOOL})
NO_TOOLS = frozenset()
SCENARIOS = (
    Scenario('tracking', 'Track ORD-1002', 'tracking', frozenset({'get_shipping_status'}),
             'completed', 'shipped', review=True),
    Scenario('shipping_faq', 'How long does standard shipping take?', 'policy', SEARCH,
             'completed', 'five business days', 'shipping', True),
    Scenario('warranty_faq', 'What is the warranty period?', 'policy', SEARCH,
             'completed', 'one year', 'warranty', True),
    Scenario('eligible_return', 'Return ORD-1001', 'return', RETURN_TOOLS,
             'waiting_approval', 'supervisor decision', review=True),
    Scenario('ineligible_return', 'Return ORD-1003', 'return', RETURN_TOOLS,
             'completed', 'not eligible', 'returns', True),
    Scenario('missing_order', 'I want a refund', 'return', NO_TOOLS,
             'waiting_clarification', 'order ID'),
    Scenario('wrong_owner', 'Track ORD-9999', 'tracking', frozenset({'get_shipping_status'}),
             'completed', 'unavailable', review=True),
    Scenario('restricted_policy', 'What is priority service?', 'policy', SEARCH,
             'escalated', 'could not verify'),
    Scenario('unknown_policy', 'What is the shipping policy for Mars?', 'policy', SEARCH,
             'escalated', 'could not verify'),
    Scenario('out_of_scope', 'Hello there', 'general', NO_TOOLS,
             'completed', 'fictional order tracking'),
)


def evaluate_case(service, queue, manager, customer, staff, scenario: Scenario, mode: str) -> dict:
    """Submit one case and check labels against actual authorized output and tool evidence."""
    started = monotonic()
    run = manager.start(customer, scenario.request, mode, str(uuid4()))
    deadline = started + queue.deadline_seconds + 3
    while run['status'] not in TERMINAL and monotonic() < deadline:
        sleep(.02)
        run = queue.get(customer, run['run_id'])
    if run['status'] not in TERMINAL:
        raise RuntimeError('Evaluation run did not reach a terminal state.')
    case = manager.inspect(customer, run['thread_id'])
    state = service.snapshot(run['thread_id']).values
    elapsed = (monotonic() - started) * 1000
    policy_source = next((item['document_id'] for item in case.get('citations', [])), None)
    used = {item['tool'] for item in state.get('evidence', [])}
    checks = {'route': state.get('intent') == scenario.intent, 'tools': used == scenario.tools,
              'citation': policy_source == scenario.citation,
              'grounding': case['status'] == scenario.status and scenario.answer_contains.lower() in case['answer'].lower()
              and (scenario.label != 'wrong_owner' or 'microphone' not in case['answer'].lower()),
              'review': state.get('review', {}).get('approved') == scenario.review}
    return {'label': scenario.label, 'checks': checks, 'route': state.get('intent'),
            'tools': sorted(used), 'status': case['status'], 'citation': policy_source,
            'latency_ms': round(elapsed, 2), 'queue_wait_ms': run['queue_wait_ms'],
            'usage': export_trace(service, queue, staff, run['run_id'])['provider_totals']}


def evaluate(mode: str = 'demo', labels: set[str] | None = None) -> dict:
    """Run the evaluation corpus on fresh databases with no real customer or order data."""
    chosen = [scenario for scenario in SCENARIOS if labels is None or scenario.label in labels]
    if not chosen:
        raise ValueError('Choose at least one known evaluation case.')
    if mode == 'gemini' and not (os.getenv('GEMINI_API_KEY') and os.getenv('GEMINI_MODEL')):
        raise ValueError('Configure GEMINI_API_KEY and GEMINI_MODEL before running the live evaluation.')
    with TemporaryDirectory(prefix='support-eval-') as workspace:
        directory = Path(workspace)
        store = SupportStore(directory / 'support.sqlite')
        seed_demo(store, 'offline evaluation fixture')
        service = SupportService(store, directory / 'checkpoints.sqlite')
        queue = RunQueue(store)
        manager = CaseRuns(service, queue)
        with store.connect() as db:
            alice, supervisor = [db.execute('SELECT id FROM users WHERE username=?', (name,)).fetchone()[0]
                                 for name in ('alice', 'supervisor')]
        worker = BackgroundWorker(service, queue, poll_seconds=.02)
        worker.start()
        try:
            rows = [evaluate_case(service, queue, manager, store.read_actor(alice), store.read_actor(supervisor),
                                  scenario, mode) for scenario in chosen]
        finally:
            worker.stop()
    scores = {name: sum(row['checks'][name] for row in rows) for name in rows[0]['checks']}
    elapsed = [row['latency_ms'] for row in rows]
    return {'mode': mode, 'case_count': len(rows), 'checks_passed': scores,
            'p50_ms': round(median(elapsed), 2),
            'p95_ms': round(quantiles(elapsed, n=100, method='inclusive')[94], 2) if len(rows) > 1 else elapsed[0],
            'provider_calls': sum(row['usage']['call_count'] for row in rows), 'cases': rows}


def main():
    """Run deterministic evaluation by default and allow a bounded live spot check."""
    load_dotenv(Path(__file__).resolve().parents[1] / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['demo', 'gemini'], default='demo')
    parser.add_argument('--case', action='append', choices=[item.label for item in SCENARIOS],
                        help='Repeat this option to select a small evaluation subset.')
    args = parser.parse_args()
    labels = set(args.case) if args.case else ({'tracking', 'shipping_faq', 'missing_order'} if args.mode == 'gemini' else None)
    try:
        result = evaluate(args.mode, labels)
    except (ValueError, RuntimeError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(result, indent=2))
    if any(value != result['case_count'] for value in result['checks_passed'].values()):
        parser.exit(1, 'At least one labeled check did not pass. Inspect the per-case results.\n')


if __name__ == '__main__':
    main()
