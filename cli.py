"""Seed the demo, export the graph, or use the authenticated local API."""

import argparse
import json
import sys
from datetime import UTC, date, datetime
from getpass import getpass
from pathlib import Path
from time import sleep, time

import httpx

from app import application_db_path
from support.embeddings import GeminiEmbedder, index_revision
from support.graph import build_graph
from support.ingestion import DocumentInput, Ingestion
from support.jobs import TERMINAL
from support.knowledge import Knowledge
from support.models import DemoBackend
from support.seed import seed_demo
from support.storage import CaseScope, SupportStore
from support.warehouse import WarehouseUnavailable, index_policies, policy_embedder


def request_case(client, args):
    """Send a case command through the same authenticated API as the browser."""
    if args.command == 'run':
        return client.post('/api/run', json={'message': args.message, 'mode': args.mode})
    if args.command == 'analytics':
        return client.post('/api/analytics/returns', json={'question': args.question, 'provider': args.provider})
    if args.command == 'show':
        return client.get('/api/thread', params={'id': args.thread_id})
    if args.command in {'run-status', 'watch'}:
        return client.get(f'/api/runs/{args.run_id}')
    if args.command == 'trace':
        return client.get(f'/api/runs/{args.run_id}/trace')
    if args.command == 'cancel':
        return client.post(f'/api/runs/{args.run_id}/cancel')
    if args.command == 'queue':
        return client.get('/api/queue')
    if args.command == 'follow-up':
        return client.post('/api/follow-up', json={
            'thread_id': args.thread_id, 'clarification_id': args.clarification_id,
            'message': args.message,
        })
    return client.post('/api/resume', json={
        'thread_id': args.thread_id,
        'decision': {'approved': args.decision == 'approve', 'note': args.note,
                     'proposal_id': args.proposal_id, 'proposal_digest': args.proposal_digest},
    })


def watch_run(client, run):
    """Poll one authorized run and print status changes to the terminal."""
    previous = None
    while True:
        status = (run['status'], run['attempts'], run['cancel_requested'])
        if status != previous:
            detail = f" ({run['reason']})" if run['reason'] else ''
            print(f"Run {run['run_id']} · {run['status']} · attempt {run['attempts']}{detail}", file=sys.stderr)
        if run['status'] in TERMINAL:
            return run
        if time() > run['deadline_at'] + 20:
            print('Stopped waiting. Check run status after the worker is available.', file=sys.stderr)
            return run
        previous = status
        sleep(0.5)
        response = client.get(f"/api/runs/{run['run_id']}")
        response.raise_for_status()
        run = response.json()


def watch_events(client, run_id: str, cursor: int):
    """Print progress and reviewed answers live, resuming from the last event ID."""
    response = client.get(f'/api/runs/{run_id}')
    response.raise_for_status()
    deadline = response.json()['deadline_at'] + 30
    # Always try once so already-completed historical runs can replay their events.
    attempted = False
    while not attempted or time() <= deadline:
        attempted = True
        try:
            headers = {'Last-Event-ID': str(cursor)} if cursor else {}
            with client.stream('GET', f'/api/runs/{run_id}/events', headers=headers) as stream:
                if not stream.is_success:
                    stream.read()
                    stream.raise_for_status()
                name, data, pending_id = '', None, None
                for line in stream.iter_lines():
                    if line.startswith('id: '):
                        pending_id = int(line[4:])
                    elif line.startswith('event: '):
                        name = line[7:]
                    elif line.startswith('data: '):
                        data = json.loads(line[6:])
                    elif not line and name and data is not None:
                        print(json.dumps({'event': name, **data}), flush=True)
                        if pending_id is not None:
                            cursor = pending_id
                        if name in {'done', 'access_ended'}:
                            return
                        name, data, pending_id = '', None, None
        except httpx.TransportError:
            print('Live stream disconnected. Reconnecting.', file=sys.stderr)
        sleep(1)
    print('Stopped waiting. Check run status for the latest result.', file=sys.stderr)


def policy_date(value):
    """Accept an ISO calendar date and interpret it as midnight UTC."""
    try:
        return int(datetime.combine(date.fromisoformat(value), datetime.min.time(), tzinfo=UTC).timestamp())
    except ValueError as error:
        raise argparse.ArgumentTypeError('Use a UTC date in YYYY-MM-DD form.') from error


def knowledge_command(args):
    """Stage, publish, withdraw, or inspect documents under local operator access."""
    store = SupportStore(application_db_path())
    store.initialize()
    ingest = Ingestion(store)
    if args.command in {'kb-stage', 'kb-stage-url'}:
        metadata = DocumentInput(document_id=args.document, title=args.title, topic=args.topic, url=args.url,
                                 effective_from=args.effective_from, effective_until=args.effective_until,
                                 customer_id=args.customer_id, answerable=args.answerable, rule_version=args.rule_version)
        version = (ingest.stage_url(args.tenant, args.source, metadata) if args.command == 'kb-stage-url'
                   else ingest.stage_file(args.tenant, args.source, metadata))
        details = ingest.inspect(args.tenant, args.document, version)['revision']
        return {'document_id': args.document, 'version': version,
                'extraction_state': details['extraction_state'], 'warnings': details['warnings']}
    if args.command == 'kb-publish':
        return {'generation': ingest.publish(args.tenant, args.document, args.version, accept_partial=args.accept_partial)}
    if args.command == 'kb-withdraw':
        return {'generation': ingest.withdraw(args.tenant, args.document)}
    if args.command == 'kb-inspect':
        return ingest.inspect(args.tenant, args.document, args.version)
    if args.command == 'kb-embed':
        return index_revision(store, args.tenant, args.document, args.version, GeminiEmbedder())
    if args.command == 'kb-search':
        with store.connect() as db:
            customer = db.execute("SELECT id,tenant_id FROM users WHERE username=? AND role='customer'",
                                  (args.user,)).fetchone()
        if customer is None:
            raise ValueError('Choose an existing customer scope with --user.')
        embedder = GeminiEmbedder() if args.strategy != 'lexical' else None
        return Knowledge(store).search(CaseScope(customer['tenant_id'], customer['id']),
                                       args.query, strategy=args.strategy, embedder=embedder)
    return ingest.status(args.tenant)


def stage_arguments(stage, source_type):
    """Share the reviewed source metadata across local files and permitted web pages."""
    stage.add_argument('tenant')
    stage.add_argument('document')
    stage.add_argument('source', type=source_type)
    stage.add_argument('--title', required=True)
    stage.add_argument('--topic', required=True, choices=['returns', 'shipping', 'warranty', 'faq', 'escalation'])
    stage.add_argument('--url')
    stage.add_argument('--effective-from', type=policy_date, default=int(time()))
    stage.add_argument('--effective-until', type=policy_date)
    stage.add_argument('--customer-id', type=int)
    stage.add_argument('--answerable', action='store_true', help='Approve complete paragraphs for verbatim answers.')
    stage.add_argument('--rule-version')


def register_knowledge_commands(commands):
    """Keep local ingestion commands separate from authenticated case operations."""
    stage_arguments(commands.add_parser('kb-stage', help='Stage a local document.'), Path)
    stage_arguments(commands.add_parser('kb-stage-url', help='Stage an allowlisted HTTPS policy page.'), str)
    publish = commands.add_parser('kb-publish', help='Publish the latest staged source revision.')
    publish.add_argument('tenant')
    publish.add_argument('document')
    publish.add_argument('version', type=int)
    publish.add_argument('--accept-partial', action='store_true', help='Publish only the usable evidence after inspection.')
    for command, help_text in [('kb-inspect', 'Show staged passages and quality flags.'),
                               ('kb-embed', 'Build live embeddings for a public revision.')]:
        operation = commands.add_parser(command, help=help_text)
        operation.add_argument('tenant')
        operation.add_argument('document')
        operation.add_argument('version', type=int)
    withdraw = commands.add_parser('kb-withdraw', help='Revoke a source, including pending revisions.')
    withdraw.add_argument('tenant')
    withdraw.add_argument('document')
    commands.add_parser('kb-status', help='Show catalog versions and lazy-refresh progress.').add_argument('tenant')
    search = commands.add_parser('kb-search', help='Inspect retrieval under the local --user customer scope.')
    search.add_argument('query')
    search.add_argument('--strategy', choices=['lexical', 'dense', 'hybrid'], default='lexical')


def main():
    """Parse local commands and print the authorized API response."""
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--user', default='alice')
    parser.add_argument('--no-wait', action='store_true', help='Print the run ID without polling after submission.')
    commands = parser.add_subparsers(dest='command', required=True)
    run = commands.add_parser('run')
    run.add_argument('message')
    run.add_argument('--mode', choices=['demo', 'gemini'], default='demo')
    resume = commands.add_parser('resume')
    resume.add_argument('thread_id')
    resume.add_argument('decision', choices=['approve', 'decline'])
    resume.add_argument('--proposal-id', required=True)
    resume.add_argument('--proposal-digest', required=True)
    resume.add_argument('--note', default='')
    commands.add_parser('show').add_argument('thread_id')
    follow_up = commands.add_parser('follow-up')
    follow_up.add_argument('thread_id')
    follow_up.add_argument('clarification_id')
    follow_up.add_argument('message')
    for name in ('run-status', 'watch', 'cancel', 'trace'):
        commands.add_parser(name).add_argument('run_id')
    events = commands.add_parser('events', help='Watch authorized run events live.')
    events.add_argument('run_id')
    events.add_argument('--after', type=int, default=0, help='Resume after this event number.')
    commands.add_parser('queue')
    commands.add_parser('graph')
    commands.add_parser('seed')
    report = commands.add_parser('analytics', help='Run the staff-only retail return-rate report.')
    report.add_argument('question')
    report.add_argument('--provider', choices=['fixture', 'gemini'], default='fixture')
    policy_index = commands.add_parser('analytics-index', help='Embed warehouse policy revisions as an operator.')
    policy_index.add_argument('--provider', choices=['fixture', 'gemini'], default='fixture')
    register_knowledge_commands(commands)
    args = parser.parse_args()

    if args.command == 'graph':
        print(build_graph(DemoBackend()).get_graph().draw_mermaid())
        return
    if args.command == 'seed':
        password = getpass('Password for the local demo accounts: ')
        if password != getpass('Repeat the password: '):
            parser.exit(1, 'Passwords did not match.\n')
        try:
            seed_demo(SupportStore(application_db_path()), password)
        except ValueError as error:
            parser.exit(1, f'{error}\n')
        print('Demo accounts, orders, and policy documents are ready. Existing data was kept.')
        return
    if args.command == 'analytics-index':
        try:
            count = index_policies(policy_embedder(args.provider))
        except (WarehouseUnavailable, ValueError) as error:
            parser.exit(1, f'{error}\n')
        print(json.dumps({'provider': args.provider, 'policy_revisions_indexed': count}))
        return
    if args.command.startswith('kb-'):
        try:
            print(json.dumps(knowledge_command(args), indent=2))
        except (OSError, ValueError) as error:
            parser.exit(1, f'{error}\n')
        return

    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{args.port}', timeout=30, trust_env=False) as client:
            client.post('/api/login', json={
                'username': args.user, 'password': getpass(f'Password for {args.user}: '),
            }).raise_for_status()
            try:
                if args.command == 'events':
                    watch_events(client, args.run_id, args.after)
                    return
                response = request_case(client, args)
                response.raise_for_status()
                if request_id := response.headers.get('X-Request-ID'):
                    print(f'Request ID: {request_id}', file=sys.stderr)
                data = response.json()
                if args.command == 'watch' or (response.status_code == 202 and not args.no_wait):
                    data = watch_run(client, data)
                    if args.command != 'watch' and data['status'] in TERMINAL:
                        case = client.get('/api/thread', params={'id': data['thread_id']})
                        case.raise_for_status()
                        data = {**case.json(), 'run_id': data['run_id']}
                print(json.dumps(data, indent=2))
            finally:
                try:
                    client.post('/api/logout', timeout=3)
                except httpx.RequestError:
                    pass  # The server-side session expires if the server is unreachable.
    except httpx.HTTPStatusError as error:
        if request_id := error.response.headers.get('X-Request-ID'):
            print(f'Request ID: {request_id}', file=sys.stderr)
        try:
            detail = error.response.json()['detail']
        except (ValueError, KeyError):
            detail = 'Unexpected server response.'
        parser.exit(1, f'{error.response.status_code} {detail}\n')
    except httpx.RequestError:
        parser.exit(1, 'Could not reach Retail Operations Intelligence. Check the server and port.\n')


if __name__ == '__main__':
    main()
