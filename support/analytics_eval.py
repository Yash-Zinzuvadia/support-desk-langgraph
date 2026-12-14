"""Score cohort metrics and historical policy citations against the retail demo labels."""

import argparse
import json
import os
from collections import Counter
from dataclasses import dataclass
from datetime import date
from math import ceil
from pathlib import Path
from time import perf_counter

from dotenv import load_dotenv

from .analytics import AnalyticsQuestion, run_report
from .embeddings import EmbeddingError, GeminiEmbedder
from .provider_usage import rate
from .warehouse import WarehouseUnavailable, index_policies, policy_embedder

MAY = 'Which categories had the highest return rates in 2025-05, and did the return policy change?'
METRIC_FIELDS = ('category', 'delivered', 'returned', 'return_rate_pct',
                 'previous_delivered', 'previous_returned', 'previous_return_rate_pct', 'change_pp')


@dataclass(frozen=True)
class Scenario:
    name: str
    tenant: str
    question: str
    month: str | None
    rows: tuple[tuple, ...]
    citations: tuple[tuple, ...]
    comparison: str
    outcome: str = 'completed'


NORTH_V1 = ('2025-04-30', 'return-window', 1, '2025-01-01', '2025-05-15',
            'Customers can request a return on eligible products within 14 days of delivery.')
NORTH_V2 = ('2025-05-31', 'return-window', 2, '2025-05-15', None,
            'Customers can request a return on eligible products within 30 days of delivery.')
SOUTH_V1 = ('return-window', 1, '2025-01-01', None,
            'Customers can request a return on eligible products within 21 days of delivery.')
NORTH_MAY = (
    ('Peripherals', 4, 3, 75, 4, 1, 25, 50),
    ('Audio', 4, 2, 50, 4, 1, 25, 25),
    ('Displays', 2, 0, 0, None, None, None, None),
)
ADAPTERS_MAY = (('Adapters', 1, 1, 100, 1, 0, 0, 100),)
CUTOVER_OLD = ('2025-04-30', 'standard-returns', 1, '2025-01-01', '2025-05-31',
               'Customers can request a return on eligible products within 15 days of delivery.')
CUTOVER_NEW = ('2025-05-31', 'standard-returns', 2, '2025-05-31', '2025-06-01',
               'Customers can request a return on eligible products within 45 days of delivery.')
GAP = ('2025-05-31', 'standard-returns', 1, '2025-05-10', None,
       'Customers can request a return on eligible products within 10 days of delivery.')
SCENARIOS = (
    Scenario('north_may', 'north', MAY, '2025-05', NORTH_MAY, (NORTH_V1, NORTH_V2), 'changed'),
    Scenario('south_may', 'south', MAY, '2025-05', (
        ('Audio', 4, 3, 75, 4, 2, 50, 25),
        ('Peripherals', 4, 0, 0, 4, 1, 25, -25),
    ), (('2025-04-30', *SOUTH_V1), ('2025-05-31', *SOUTH_V1)), 'same_revision'),
    Scenario('north_april_tie', 'north', 'Category return rates in 2025-04?', '2025-04', (
        ('Audio', 4, 1, 25, None, None, None, None),
        ('Peripherals', 4, 1, 25, None, None, None, None),
    ), (('2025-03-31', *NORTH_V1[1:]), NORTH_V1), 'same_revision'),
    Scenario('relative_month', 'north', 'Category return rates last month?', '2025-05', NORTH_MAY,
             (NORTH_V1, NORTH_V2), 'changed'),
    Scenario('month_end_cutover', 'eval-cutover', 'Rank the 2025-05 return rates by category.', '2025-05',
             ADAPTERS_MAY, (CUTOVER_OLD, CUTOVER_NEW), 'changed'),
    Scenario('no_prior_policy', 'eval-gap', MAY, '2025-05', ADAPTERS_MAY, (GAP,), 'unverified'),
    Scenario('only_expired_and_future_policies', 'eval-no-policy', MAY, '2025-05', ADAPTERS_MAY, (), 'unverified'),
    Scenario('empty_delivery_cohort', 'eval-empty', MAY, '2025-05', (), (), 'unverified', 'no_deliveries'),
    Scenario('incomplete_cohort', 'north', 'Category return rates in 2025-06?', '2025-06', (), (), 'unverified', 'no_coverage'),
    Scenario('outside_coverage', 'south', 'Category return rates in 2025-03?', '2025-03', (), (), 'unverified', 'no_coverage'),
    Scenario('invalid_month', 'north', 'Category return rates in 2025-13?', None, (), (), 'unverified', 'invalid_question'),
    Scenario('ambiguous_period', 'north', 'Return rates for 2025-04 and 2025-05?', None, (), (), 'unverified', 'invalid_question'),
    Scenario('unsupported_metric', 'north', 'Revenue by category in 2025-05?', None, (), (), 'unverified', 'invalid_question'),
)
EVAL_TENANTS = sorted({case.tenant for case in SCENARIOS})


def p95(samples):
    """Use the nearest rank and leave an empty sample unmeasured."""
    return round(sorted(samples)[ceil(len(samples) * .95) - 1], 2) if samples else None


def usage(events):
    """Report partial metering without presenting known spend as the total."""
    costs = [event['estimated_usd'] for event in events if event['estimated_usd'] is not None]
    known = round(sum(costs), 10)
    sources = Counter(event['input_token_source'] or 'unavailable' for event in events)
    return {
        'calls': len(events), 'failed_calls': sum(event['status'] != 'ok' for event in events),
        'models': sorted({event['model'] for event in events}),
        'known_input_tokens': sum(event['input_tokens'] or 0 for event in events),
        'input_token_sources': dict(sources), 'unpriced_calls': len(events) - len(costs),
        'known_estimated_usd': known, 'total_estimated_usd': known if len(events) == len(costs) else None,
        'provider_p95_ms': p95([event['duration_ms'] for event in events if event['status'] == 'ok']),
    }


def citation_key(source):
    return (source['as_of'].isoformat(), source['source_id'], source['revision'],
            source['effective_from'].isoformat(),
            source['effective_until'].isoformat() if source['effective_until'] else None, source['excerpt'])


def evaluate_case(label, provider, attempt):
    events = []
    started = perf_counter()
    report = None
    try:
        embedder = (GeminiEmbedder(observer=events.append, meter_missing_tokens=True)
                    if provider == 'gemini' else policy_embedder(provider))
        report = run_report(label.tenant, label.question, today=date(2025, 6, 14), embedder=embedder)
        outcome = report['status']
    except AnalyticsQuestion:
        outcome = 'invalid_question'
    except EmbeddingError:
        outcome = 'embedding_error'
    except WarehouseUnavailable:
        outcome = 'warehouse_error'
    wall_ms = (perf_counter() - started) * 1000
    elapsed_ms = max(0, wall_ms - sum(event.get('token_count_ms', 0) for event in events))
    citations = tuple(citation_key(item) for item in report['citations']) if report else ()
    rows = tuple(tuple(row[key] for key in METRIC_FIELDS) for row in report['categories']) if report else ()
    checks = {'outcome': outcome == label.outcome}
    if label.month is not None:
        summary = report['summary'] if report else ''
        checks.update(
            scope_and_period=bool(report) and (report['tenant'], report['month']) == (label.tenant, label.month),
            sql_metrics=bool(report) and rows == label.rows,
            policy_citations=bool(report) and citations == label.citations,
            policy_comparison=bool(report) and report['policy_comparison'] == label.comparison,
            summary_grounding=(bool(report) and ('[M1]' in summary) == bool(label.rows)
                               and ('[P1] [P2]' in summary) == (label.comparison != 'unverified')
                               and ('Causation is untested.' in summary) == (label.comparison == 'changed')),
        )
    if provider == 'gemini':
        checks['provider_calls'] = len(events) == int(bool(label.rows))
    return {
        'case': label.name, 'attempt': attempt, 'outcome': outcome, 'checks': checks,
        'latency_ms': elapsed_ms, 'wall_ms': round(wall_ms, 2), 'includes_policy_lookup': bool(label.rows),
        'ranked_categories': [row[0] for row in rows], 'expected_citations': label.citations,
        'retrieved_citations': citations, 'citation_matches': sum((Counter(label.citations) & Counter(citations)).values()),
        'provider_usage': usage(events),
    }, events


def evaluate(provider='fixture', *, scenarios=SCENARIOS, repeats=1, build_index=False):
    if provider == 'gemini' and not os.getenv('GEMINI_API_KEY'):
        raise EmbeddingError('Set GEMINI_API_KEY before running the live analytics evaluation.')
    if not os.getenv('RETAIL_WAREHOUSE_DSN'):
        raise WarehouseUnavailable('Set RETAIL_WAREHOUSE_DSN to the demo warehouse reader connection.')
    index = None
    if build_index:
        index_events = []
        embedder = (GeminiEmbedder(observer=index_events.append, meter_missing_tokens=True)
                    if provider == 'gemini' else policy_embedder(provider))
        count = index_policies(embedder, tenants=EVAL_TENANTS)
        index = {'revisions_indexed': count, **usage(index_events)}
    cases, events = [], []
    for attempt in range(1, repeats + 1):
        for label in scenarios:
            case, observed = evaluate_case(label, provider, attempt)
            cases.append(case)
            events.extend(observed)
    totals = Counter(key for case in cases for key, passed in case['checks'].items() if passed)
    scored = [case for case in cases if 'policy_citations' in case['checks']]
    expected = sum(len(case['expected_citations']) for case in scored)
    returned = sum(len(case['retrieved_citations']) for case in scored)
    matches = sum(case['citation_matches'] for case in scored)
    retrieval = [case['latency_ms'] for case in cases if case['outcome'] == 'completed' and case['includes_policy_lookup']]
    for case in cases:
        case['latency_ms'] = round(case['latency_ms'], 2)
    return {
        'provider': provider, 'repeats': repeats,
        'cases_passed': sum(all(case['checks'].values()) for case in cases), 'case_count': len(cases),
        'checks_passed': {key: totals[key] for key in sorted({key for case in cases for key in case['checks']})},
        'citation_metrics': {'expected': expected, 'returned': returned, 'exact_matches': matches,
                             'precision': matches / returned if returned else None,
                             'recall': matches / expected if expected else None,
                             'exact_case_accuracy': totals['policy_citations'] / len(scored) if scored else None,
                             'scored_cases': len(scored)},
        'latency': {'all_p95_ms': p95([case['latency_ms'] for case in cases]),
                    'completed_policy_lookup_p95_ms': p95(retrieval), 'completed_policy_lookup_samples': len(retrieval)},
        'embedding_usd_per_million_input_tokens': rate('SUPPORT_EMBED_INPUT_USD_PER_MILLION') if provider == 'gemini' else None,
        'query_usage': usage(events), 'index_usage': index, 'cases': cases,
    }


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / '.env')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=['fixture', 'gemini'], default='fixture')
    parser.add_argument('--repeats', type=int, choices=range(1, 6), default=1)
    parser.add_argument('--case', action='append', choices=[case.name for case in SCENARIOS],
                        help='Select scenarios. Repeat the option to select more than one.')
    parser.add_argument('--index', action='store_true', help='Index the demo policy revisions and measure setup cost separately.')
    args = parser.parse_args()
    try:
        scenarios = tuple(case for case in SCENARIOS if not args.case or case.name in args.case)
        report = evaluate(args.provider, scenarios=scenarios, repeats=args.repeats, build_index=args.index)
    except (WarehouseUnavailable, EmbeddingError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(report, indent=2))
    return int(report['cases_passed'] != report['case_count'])


if __name__ == '__main__':
    raise SystemExit(main())
