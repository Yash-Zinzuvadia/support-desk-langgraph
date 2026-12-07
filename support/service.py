"""Authorize case access before loading or resuming the LangGraph checkpoint."""

import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command

from .graph import build_graph, initial_state, order_ids
from .knowledge import Knowledge, citation_view, current_return_reference
from .knowledge_answers import KB_TOOL
from .models import DemoBackend, GeminiBackend
from .prompts import PROMPT_VERSION
from .provider_usage import RunObservations
from .returns import ReturnWorkflow, SimulatedCommerce, proposal_expired
from .schemas import WORKFLOW_VERSION, HumanDecision, RecordedDecision
from .storage import BUSY_TIMEOUT_MS, Actor, CaseForbidden, SupportStore
from .tools import POLICY, POLICY_VERSION, ToolContext

# The synchronous demo uses one process and serializes graph operations.
_GRAPH_LOCK = Lock()
LABELED_CREDENTIAL = re.compile(
    r'\b(authorization\s*:\s*bearer\b|password\s*[:=]|(?:gemini[_-]|x[-_])?api[_ -]?key\s*[:=])[^\r\n]*',
    re.I,
)


class CaseStateConflict(ValueError):
    """The case exists but cannot perform the requested operation."""


class InvalidCaseRequest(ValueError):
    """The customer supplied invalid case input."""


def checked_message(message: str) -> str:
    """Validate request text and remove known or explicitly labeled credentials."""
    if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000:
        raise InvalidCaseRequest('Enter a request of 1 to 2000 characters.')
    message = LABELED_CREDENTIAL.sub(r'\1 [redacted]', message)
    if provider_key := os.getenv('GEMINI_API_KEY'):
        message = message.replace(provider_key, '[redacted]')
    if len(order_ids(message)) > 1:
        raise InvalidCaseRequest('Use one order ID per request in this demo.')
    return message.strip()


def pending_pause(snapshot) -> dict | None:
    """Find the single active interrupt published by this workflow."""
    return next((item.value for task in snapshot.tasks for item in task.interrupts), None)


def current_workflow(state: dict) -> bool:
    """Check whether the saved state and prompt contracts permit a resume."""
    return state.get('workflow_version') == WORKFLOW_VERSION and state.get('prompt_version') == PROMPT_VERSION


def continuation_value(actor: Actor, node: str, value):
    """Validate a reply or decision and attach the authenticated supervisor."""
    if node == 'clarify':
        if actor.role != 'customer':
            raise CaseForbidden('Only the owning customer can answer a clarification.')
        return checked_message(value)
    if actor.role != 'supervisor':
        raise CaseForbidden('Only a supervisor can decide a return request.')
    decision = HumanDecision.model_validate(value)
    return RecordedDecision(**decision.model_dump(), supervisor_id=actor.user_id).model_dump()


def check_pause(snapshot, node: str, clarification_id=None, *, decision=None):
    """Ensure the requested operation still matches the active interrupt."""
    pause = pending_pause(snapshot)
    if pause and not current_workflow(snapshot.values):
        raise CaseStateConflict('This case paused on an older workflow. Start a new case to continue.')
    if snapshot.next != (node,) or not pause:
        action = 'a clarification' if node == 'clarify' else 'approval'
        raise CaseStateConflict(f'This case is not waiting for {action}.')
    if node == 'clarify' and clarification_id != pause.get('clarification_id'):
        raise CaseStateConflict('This clarification has changed. Reload the case and try again.')
    if node == 'human_approval':
        for field in ('proposal_id', 'proposal_digest'):
            if decision[field] != pause[field]:
                raise CaseStateConflict('This decision does not match the current return proposal.')
        if proposal_expired(pause):
            raise CaseStateConflict('The return proposal expired. Start a new case for fresh approval.')


def checkpoint_finished(snapshot, run_id: str) -> bool:
    """Recognize that a specific run already reached an end or human pause."""
    terminal = not snapshot.next and snapshot.values.get('status') in {'completed', 'escalated'}
    return snapshot.values.get('run_id') == run_id and (terminal or pending_pause(snapshot) is not None)


def diagnostic_evidence(entry: dict) -> dict:
    """Show tool timing and source provenance without exposing retrieved passage text."""
    result = {key: entry[key] for key in ('tool', 'result', 'source_id', 'policy_version', 'observed_at') if key in entry}
    if entry['tool'] == KB_TOOL:
        search = entry['result']
        result['result'] = ({'error': search['error']} if 'error' in search else {
            'generation': search['generation'], 'overflow': search['overflow'],
            'passage_count': len(search['passages']),
        })
        if 'retrieval' in search:
            result['result']['retrieval'] = search['retrieval']
    return result


class SupportService:
    """Authorize case reads and execute or reconcile an individual graph invocation."""

    def __init__(self, store: SupportStore, checkpoint_db: str | Path, backend_factory=None, *, commerce=None):
        """Keep application records and graph snapshots in separate files."""
        self.store = store
        self.commerce = commerce or SimulatedCommerce(store)
        self.returns = ReturnWorkflow(store, self.commerce)
        self.checkpoint_db = Path(checkpoint_db)
        if self.store.path.resolve() == self.checkpoint_db.resolve():
            raise ValueError('Use different files for application data and checkpoints.')
        self.checkpoint_db.parent.mkdir(parents=True, exist_ok=True)
        self.backend_factory = backend_factory or (
            lambda mode: DemoBackend() if mode == 'demo' else GeminiBackend()
        )

    @contextmanager
    def checkpointer(self):
        """Open a SQLite checkpointer for the duration of a graph operation."""
        with closing(sqlite3.connect(
            self.checkpoint_db, timeout=BUSY_TIMEOUT_MS / 1000, check_same_thread=False,
        )) as db:
            yield SqliteSaver(db)

    @staticmethod
    def config(thread_id: str):
        """Normalize the thread key and limit graph depth and tool concurrency."""
        try:
            canonical_id = str(UUID(thread_id))
        except (ValueError, TypeError, AttributeError):
            raise InvalidCaseRequest('Invalid thread ID.') from None
        return {'configurable': {'thread_id': canonical_id}, 'recursion_limit': 40, 'max_concurrency': 2}

    def serialize(self, snapshot, thread_id: str, actor: Actor, scope):
        """Return a scoped case view and only safe context diagnostics for staff."""
        state = snapshot.values
        if not state:
            raise CaseStateConflict('Case workflow is unavailable. Start a new case.')
        pause = pending_pause(snapshot)
        answer = state.get('answer', '')
        status = state.get('status', 'running')
        if pause and not current_workflow(state):
            status = 'requires_restart'
            answer = 'This case paused on an older workflow. Start a new case to continue.'
            pause = None
        elif pause and pause['kind'] == 'clarification':
            status, answer = 'waiting_clarification', pause['question']
        elif pause and proposal_expired(pause):
            status, answer = 'requires_restart', 'The return proposal expired. Start a new case for fresh approval.'
        elif pause:
            status, answer = 'waiting_approval', 'Your return request is waiting for a supervisor decision.'
        result = dict(thread_id=thread_id, mode=state['mode'], status=status, answer=answer)
        if status == 'completed' and state.get('intent') == 'policy':
            citation = Knowledge(self.store).read_release(thread_id, scope, answer, allow_private=actor.role == 'customer')
            if citation is None:
                result.update(status='requires_restart', answer='A current policy answer is unavailable in this case. Start a new case.')
            else:
                result['citations'] = [citation]
        elif status == 'completed' and (passage := state.get('knowledge_reference')):
            with self.store.connect() as db:
                db.execute('BEGIN')
                current = current_return_reference(db, scope, passage, POLICY, POLICY_VERSION)
            if current:
                result['citations'] = [citation_view(passage)]
            else:
                result.update(status='requires_restart', answer='The return policy changed. Start a new case.')
        if state.get('return_id'):
            result['return_id'] = state['return_id']
        if actor.role == 'customer' and status == 'waiting_clarification':
            result['clarification'] = {key: pause[key] for key in ('clarification_id', 'question')}
        if actor.role in {'agent', 'supervisor'}:
            trace = state.get('trace', [])
            route = next((entry['detail'] for entry in trace if entry['node'] == 'triage'
                          and isinstance(entry['detail'], dict) and 'method' in entry['detail']), None)
            result.update(
                trace=[entry['node'] for entry in trace],
                route=route,
                workflow_failure=state.get('error') or None,
                context_usage=[entry['context_usage'] for entry in trace if 'context_usage' in entry],
                evidence=[diagnostic_evidence(entry) for entry in state.get('evidence', [])],
                next_nodes=list(snapshot.next),
                model_turns=state.get('model_turns', 0),
            )
            if state.get('intent') == 'policy':
                result['knowledge'] = {'cache': state.get('knowledge_cache'), 'generation': state.get('knowledge_generation'),
                                       'refresh_retries': state.get('knowledge_retries', 0)}
        if actor.role == 'supervisor' and status == 'waiting_approval':
            result['pause'] = {key: pause[key] for key in (
                'order_id', 'question', 'proposal_id', 'proposal_digest', 'expires_at', 'action', 'policy_version',
                'policy_citation',
            )}
        return result

    def start(self, actor: Actor, request: str, mode='demo'):
        """Open a new authorized case and run its graph until it pauses or ends."""
        request = checked_message(request)
        if mode not in {'demo', 'gemini'}:
            raise InvalidCaseRequest('Mode must be demo or gemini.')
        thread_id = str(uuid4())
        config = self.config(thread_id)
        scope = self.store.create_case(thread_id, actor)
        with _GRAPH_LOCK, self.checkpointer() as saver:
            graph = build_graph(self.backend_factory(mode), saver, commerce=self.commerce)
            graph.invoke(initial_state(request, mode), config, context=ToolContext(self.store, scope))
            return self.serialize(graph.get_state(config), thread_id, actor, scope)

    def inspect(self, actor: Actor, thread_id: str):
        """Authorize the case before reading its persisted workflow state."""
        config = self.config(thread_id)
        thread_id = config['configurable']['thread_id']
        scope = self.store.case_scope(thread_id, actor)
        result = self.serialize(self.snapshot(thread_id), thread_id, actor, scope)
        return {**result, **self.returns.case_details(thread_id, staff=actor.role != 'customer')}

    def snapshot(self, thread_id: str):
        """Read a checkpoint for a caller that already checked case access."""
        with self.checkpointer() as saver:
            return build_graph(DemoBackend(), saver).get_state(self.config(thread_id))

    def execute_run(self, run, guard):
        """Start the queued operation or resume the checkpoint of the same run."""
        actor = self.store.read_actor(run['actor_id'])
        if actor is None:
            raise CaseForbidden('The submitting account no longer has access.')
        thread_id, operation = run['thread_id'], run['operation']
        scope = self.store.case_scope(thread_id, actor)
        payload = json.loads(run['payload'])
        # A retry rechecks the current account even when its prior graph work is saved.
        if operation == 'start':
            if actor.role != 'customer':
                raise CaseForbidden('Only customers can open a case.')
            value = payload['message']
        else:
            value = continuation_value(actor, operation, payload['value'])
        config = self.config(thread_id)
        with _GRAPH_LOCK, self.checkpointer() as saver:
            guard()
            snapshot = build_graph(DemoBackend(), saver).get_state(config)
            if checkpoint_finished(snapshot, run['id']):
                return
            if snapshot.values and not current_workflow(snapshot.values):
                raise CaseStateConflict('This case uses an older workflow. Start a new case to continue.')
            if snapshot.values.get('run_id') == run['id']:
                # LangGraph replays the unfinished node on this already-started run.
                graph_input = None
            elif operation == 'start' and not snapshot.values:
                graph_input = {**initial_state(value, payload['mode']), 'run_id': run['id']}
            elif operation != 'start':
                check_pause(snapshot, operation, payload.get('clarification_id'), decision=value)
                graph_input = Command(resume={'run_id': run['id'], 'value': value})
            else:
                raise CaseStateConflict('This case already has a workflow checkpoint.')
            mode = snapshot.values.get('mode') or payload['mode']
            backend = self.backend_factory(mode)
            observe = RunObservations(self.store, run).record if mode == 'gemini' else None
            if isinstance(backend, GeminiBackend):
                backend.observer = observe
            graph = build_graph(backend, saver, guard=guard, commerce=self.commerce)
            graph.invoke(graph_input, config, context=ToolContext(self.store, scope, observe))
            guard()
            if not checkpoint_finished(graph.get_state(config), run['id']):
                raise CaseStateConflict('Workflow did not reach a saved end or pause.')

    def follow_up(self, actor: Actor, thread_id: str, clarification_id: str, message: str):
        """Resume the current clarification using a reply from the owning customer."""
        return self._continue(actor, thread_id, 'clarify', message, clarification_id=clarification_id)

    def resume(self, actor: Actor, thread_id: str, decision: HumanDecision):
        """Resume a pending return decision using the authenticated supervisor."""
        return self._continue(actor, thread_id, 'human_approval', decision)

    def _continue(self, actor: Actor, thread_id: str, node: str, value, *, clarification_id=None):
        """Check role, version, and interrupt type before invoking Command.resume."""
        config = self.config(thread_id)
        thread_id = config['configurable']['thread_id']
        scope = self.store.case_scope(thread_id, actor)
        value = continuation_value(actor, node, value)
        with _GRAPH_LOCK, self.checkpointer() as saver:
            reader = build_graph(DemoBackend(), saver)
            snapshot = reader.get_state(config)
            check_pause(snapshot, node, clarification_id, decision=value)
            graph = build_graph(self.backend_factory(snapshot.values['mode']), saver, commerce=self.commerce)
            graph.invoke(Command(resume=value), config, context=ToolContext(self.store, scope))
            return self.serialize(graph.get_state(config), thread_id, actor, scope)
