"""Plan a bounded retail analytics question and synthesize warehouse evidence."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from .embeddings import Embedder
from .warehouse import RETURN_WINDOW_DAYS, policy_embedder, read_evidence

MONTH = re.compile(r'(?<![\w-])\d{4}-\d{2}(?![\w-])', re.ASCII)
RETURN_RATE = re.compile(r'\breturn rates?\b', re.I)
LAST_MONTH = re.compile(r'\blast month\b', re.I)
POLICY_QUERY = 'What is the return eligibility window and deadline for eligible retail products?'
METRIC = 'category_return_rate_v1'


class AnalyticsQuestion(ValueError):
    """Report a question outside the supported query contract."""


@dataclass(frozen=True)
class Period:
    previous: date
    month: date
    end: date


@dataclass(frozen=True)
class ReportContext:
    tenant: str
    embedder: Embedder
    today: date


class ReportState(TypedDict, total=False):
    question: str
    period: Period
    coverage: bool
    rows: list[dict]
    policies: list[dict]
    report: dict


def plan_report(state: ReportState, runtime: Runtime[ReportContext]):
    """Resolve one explicit month or last month into half-open SQL bounds."""
    question = state['question']
    months = MONTH.findall(question)
    relative = bool(LAST_MONTH.search(question))
    if not RETURN_RATE.search(question) or len(months) + relative != 1:
        raise AnalyticsQuestion('Ask for category return rates for one month, using YYYY-MM or last month.')
    try:
        month = ((runtime.context.today.replace(day=1) - timedelta(days=1)).replace(day=1)
                 if relative else date.fromisoformat(months[0] + '-01'))
        previous = (month - timedelta(days=1)).replace(day=1)
        end = (month + timedelta(days=31)).replace(day=1)
        # Reserve the warehouse's follow-up window within the supported date range.
        if end > date.max - timedelta(days=RETURN_WINDOW_DAYS - 1):
            raise OverflowError
    except (ValueError, OverflowError):
        raise AnalyticsQuestion('Choose a valid reporting month in YYYY-MM format.') from None
    return {'period': Period(previous, month, end)}


def collect_evidence(state: ReportState, runtime: Runtime[ReportContext]):
    """Run allowlisted SQL and retrieve effective policy excerpts for both month ends."""
    context = runtime.context
    coverage, rows, policies = read_evidence(context.tenant, state['period'], context.embedder, POLICY_QUERY)
    return {'coverage': coverage, 'rows': rows, 'policies': policies}


def compose_report(state: ReportState, runtime: Runtime[ReportContext]):
    """Render fixed statements from evidence, including missing data and limits."""
    period = state['period']
    month, previous = (day.isoformat()[:7] for day in (period.month, period.previous))
    report = {
        'tenant': runtime.context.tenant,
        'month': month,
        'previous_month': previous,
        'metric_source': METRIC,
        'metric_table': 'retail.deliveries',
        'metric_definition': f'Orders returned within {RETURN_WINDOW_DAYS} days of delivery divided by delivered '
                             'orders in the same category and delivery month.',
        'embedding_provider': runtime.context.embedder.profile.provider,
        'status': 'completed',
        'categories': [], 'citations': [], 'policy_comparison': 'unverified',
    }
    if not state['coverage']:
        report['status'] = 'no_coverage'
        report['summary'] = 'The warehouse lacks a fully observed delivery cohort for this month.'
    elif not state['rows']:
        report['status'] = 'no_deliveries'
        report['summary'] = 'No deliveries were recorded for this month.'
    else:
        categories = report['categories'] = state['rows']
        top = categories[0]
        report['summary'] = (f"The highest category return rate in {month} was {top['return_rate_pct']:.2f}%. "
                             f"{top['category']} recorded {top['returned']} returns across {top['delivered']} deliveries. [M1]")
        citations = report['citations'] = [
            {'citation': f'P{i}', **policy} for i, policy in enumerate(state['policies'], 1)
        ]
        if len(citations) == 2 and citations[0]['source_id'] == citations[1]['source_id']:
            if citations[0]['revision'] == citations[1]['revision']:
                report['policy_comparison'] = 'same_revision'
                report['summary'] += ' The same cited policy revision was in effect at both month ends. [P1] [P2]'
            else:
                report['policy_comparison'] = 'changed'
                report['summary'] += (' The cited policy revision changed between month ends. [P1] [P2]'
                                      ' The data shows timing only. Causation is untested.')
        else:
            report['summary'] += ' There is insufficient comparable policy evidence for these month ends.'
    return {'report': report}


builder = StateGraph(ReportState, context_schema=ReportContext)
builder.add_node('plan_report', plan_report)
builder.add_node('collect_evidence', collect_evidence)
builder.add_node('compose_report', compose_report)
builder.add_edge(START, 'plan_report')
builder.add_edge('plan_report', 'collect_evidence')
builder.add_edge('collect_evidence', 'compose_report')
builder.add_edge('compose_report', END)
analytics_graph = builder.compile()


def run_report(tenant: str, question: str, provider='fixture', *, today=None, embedder=None):
    context = ReportContext(tenant, embedder or policy_embedder(provider), today or datetime.now(UTC).date())
    return analytics_graph.invoke({'question': question}, context=context)['report']
