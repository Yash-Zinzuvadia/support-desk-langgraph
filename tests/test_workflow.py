"""Exercise the actual graph, model boundaries, and SQLite resumes."""

import json
import subprocess
import sys
from uuid import uuid4

import pytest
from conftest import decision_for
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError

from support.graph import build_graph, initial_state
from support.context import build_reviewer_context, build_specialist_context, build_triage_context
from support.models import DemoBackend, GeminiBackend
from support.schemas import Review, Routing
from support.service import CaseStateConflict, SupportService
from support.storage import CaseNotFound, CaseScope
from support.tools import TOOLS, OrderInput, ToolContext


@pytest.fixture
def service(store, tmp_path):
    return SupportService(store, tmp_path / 'checkpoints.sqlite')


def test_eligible_return_pauses_and_approves(service, actors):
    result = service.start(actors['alice'], 'Can I return ORD-1001?')
    assert result['status'] == 'waiting_approval'
    assert set(result) == {'thread_id', 'status', 'mode', 'answer'}

    case_id = result['thread_id']
    staff = service.inspect(actors['supervisor'], case_id)
    assert staff['pause']['order_id'] == 'ORD-1001'
    assert staff['model_turns'] == 2 and staff['next_nodes'] == ['human_approval']
    assert staff['trace'] == ['triage', 'specialist', 'tools', 'specialist', 'review', 'prepare_return']

    end = service.resume(actors['supervisor'], case_id, decision_for(staff['pause'], note='Checked'))
    assert end['status'] == 'completed' and 'pause' not in end
    assert 'approved' in end['answer'] and 'No refund' in end['answer']
    assert end['return_id'].startswith('RET-')
    assert [entry['tool'] for entry in end['evidence']] == [
        'get_order', 'get_return_policy', 'check_return_eligibility', 'search_knowledge_base',
    ]
    assert end['trace'].count('human_approval') == 1
    with service.checkpointer() as saver:
        snapshot = saver.get(service.config(case_id))
    assert snapshot['channel_values']['human_decision']['supervisor_id'] == actors['supervisor'].user_id


def test_human_decline(service, actors):
    result = service.start(actors['alice'], 'Refund ORD-1001')
    supervisor = actors['supervisor']
    proposal = service.inspect(supervisor, result['thread_id'])['pause']
    end = service.resume(supervisor, result['thread_id'], decision_for(proposal, approved=False))
    assert 'declined' in end['answer']


@pytest.mark.parametrize('order_id', ['ORD-1002', 'ORD-1003'])
def test_ineligible_skips_pause(service, actors, order_id):
    result = service.start(actors['alice'], f'Return {order_id}')
    assert result['status'] == 'completed' and 'not eligible' in result['answer']


def test_tracking(service, actors):
    result = service.start(actors['alice'], 'Where is order ORD-1002?')
    assert 'shipped' in result['answer']
    staff = service.inspect(actors['agent'], result['thread_id'])
    assert [entry['tool'] for entry in staff['evidence']] == ['get_shipping_status']


def test_general(service, actors):
    result = service.start(actors['alice'], 'Hello')
    staff = service.inspect(actors['agent'], result['thread_id'])
    assert staff['status'] == 'completed' and staff['evidence'] == [] and staff['model_turns'] == 0


def test_missing_id(service, actors):
    result = service.start(actors['alice'], 'I want a refund')
    staff = service.inspect(actors['agent'], result['thread_id'])
    assert 'provide your order ID' in staff['answer'] and staff['evidence'] == []


@pytest.mark.parametrize('order_id', ['ORD-9999', 'ORD-0000'])
def test_order_access_boundary(service, actors, order_id):
    result = service.start(actors['alice'], f'Return {order_id}')
    staff = service.inspect(actors['agent'], result['thread_id'])
    assert 'unavailable' in staff['answer'] and 'Studio microphone' not in json.dumps(staff)
    assert result['status'] == 'completed'


def test_same_order_id_can_exist_in_two_tenants(service, actors):
    north = service.start(actors['alice'], 'Track ORD-1001')
    south = service.start(actors['carol'], 'Track ORD-1001')
    assert 'Headphones' in north['answer'] and 'Portable monitor' not in north['answer']
    assert 'Portable monitor' in south['answer'] and 'Headphones' not in south['answer']


def test_tool_schema_keeps_runtime_private():
    for tool in TOOLS:
        properties = tool.tool_call_schema.model_json_schema().get('properties', {})
        expected = {'get_return_policy': set(), 'search_knowledge_base': {'query'}}
        assert set(properties) == expected.get(tool.name, {'order_id'})
    for args in [{'order_id': 'ORD-1001', 'customer_id': 'bob'}, {'order_id': 1001}]:
        with pytest.raises(ValidationError):
            OrderInput.model_validate(args)


def test_duplicate_resume(service, actors):
    result = service.start(actors['alice'], 'Return ORD-1001')
    decision = decision_for(service.inspect(actors['supervisor'], result['thread_id'])['pause'])
    service.resume(actors['supervisor'], result['thread_id'], decision)
    with pytest.raises(CaseStateConflict, match='not waiting'):
        service.resume(actors['supervisor'], result['thread_id'], decision)


def test_bad_decision_leaves_pause(service, actors):
    result = service.start(actors['alice'], 'Return ORD-1001')
    with pytest.raises(ValidationError):
        service.resume(actors['supervisor'], result['thread_id'], decision_for(approved='yes'))
    assert service.inspect(actors['alice'], result['thread_id'])['status'] == 'waiting_approval'


@pytest.mark.parametrize('message', ['', None, 'x' * 2001, 'Return ORD-1001 and ORD-1003'])
def test_invalid_request(service, actors, message):
    with pytest.raises(ValueError):
        service.start(actors['alice'], message)


def test_invalid_mode_thread(service, actors):
    with pytest.raises(ValueError):
        service.start(actors['alice'], 'hello', 'bad')
    with pytest.raises(ValueError):
        service.inspect(actors['alice'], 'bad-id')
    with pytest.raises(CaseNotFound):
        service.inspect(actors['alice'], str(uuid4()))


class RejectBackend(DemoBackend):
    def review(self, _state):
        return Review(approved=False, reason='Test rejection.')


class MissingEvidence(DemoBackend):
    def specialist(self, _state):
        return AIMessage(content='ORD-1001 is eligible.')


def proposal(tool, args):
    return AIMessage(content='', tool_calls=[
        {'name': tool, 'args': args, 'id': str(uuid4()), 'type': 'tool_call'},
    ])


class LoopBackend(DemoBackend):
    def specialist(self, _state):
        return proposal('get_order', {'order_id': 'ORD-1001'})


class BadRoute(DemoBackend):
    def triage(self, _request):
        return {'intent': 'invented', 'reason': 'invalid'}


class InventedId(DemoBackend):
    def specialist(self, _state):
        return proposal('get_order', {'order_id': 'ORD-1002'})


class UnknownTool(DemoBackend):
    def specialist(self, _state):
        return proposal('execute_return', {'order_id': 'ORD-1001'})


class InventedScope(DemoBackend):
    def specialist(self, _state):
        return proposal('get_order', {'order_id': 'ORD-1001', 'runtime': {'scope': 'bob'}})


class InvalidArguments(DemoBackend):
    def specialist(self, _state):
        return proposal('get_order', {'order_id': 1001})


@pytest.mark.parametrize('backend', [
    RejectBackend, MissingEvidence, LoopBackend, BadRoute, InventedId, UnknownTool, InventedScope, InvalidArguments,
])
def test_failures_escalate_without_approval(store, actors, tmp_path, backend):
    service = SupportService(store, tmp_path / 'checkpoints.sqlite', lambda _mode: backend())
    result = service.start(actors['alice'], 'Return ORD-1001')
    staff = service.inspect(actors['supervisor'], result['thread_id'])
    assert staff['status'] == 'escalated' and 'pause' not in staff
    if backend is LoopBackend:
        assert staff['model_turns'] == 6 and len(staff['evidence']) == 6
    if backend in {MissingEvidence, InventedId, UnknownTool, InventedScope, InvalidArguments}:
        assert staff['evidence'] == []


def test_reducer_retains_message_roundtrip(store, actors):
    graph = build_graph(DemoBackend(), InMemorySaver())
    actor = actors['alice']
    context = ToolContext(store, CaseScope(actor.tenant_id, actor.user_id))
    result = graph.invoke(initial_state('Track ORD-1001'), {'configurable': {'thread_id': 'test'}}, context=context)
    messages = result['messages']
    assert [type(message) for message in messages] == [HumanMessage, AIMessage, ToolMessage, AIMessage]
    assert messages[1].tool_calls[0]['id'] == messages[2].tool_call_id


def test_gemini_adapter_bindings_without_network():
    class Stub:
        schema = None

        def with_structured_output(self, schema, method, include_raw):
            assert method == 'json_schema' and include_raw
            self.schema = schema
            return self

        def bind_tools(self, tools):
            assert {tool.name for tool in tools} == {'get_shipping_status'}
            self.schema = None
            return self

        def invoke(self, messages, *, max_output_tokens):
            assert messages[0].type == 'system'
            if self.schema is Routing:
                assert max_output_tokens == 384
                return {'parsed': Routing(intent='tracking', reason='test'), 'parsing_error': None, 'raw': AIMessage(content='')}
            if self.schema is Review:
                assert max_output_tokens == 512
                return {'parsed': Review(approved=True, reason='test'), 'parsing_error': None, 'raw': AIMessage(content='')}
            assert max_output_tokens == 1024
            return AIMessage(content='test draft')

    backend = GeminiBackend()
    backend._model = Stub()
    state = initial_state('Track ORD-1001')
    assert backend.triage(build_triage_context(state)).intent == 'tracking'
    state.update(intent='tracking', order_id='ORD-1001', draft='draft')
    assert backend.specialist(build_specialist_context(state)).content == 'test draft'
    assert backend.review(build_reviewer_context(state)).approved


def test_missing_gemini_key(monkeypatch):
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    with pytest.raises(ValueError, match='GEMINI_API_KEY'):
        _ = GeminiBackend().model


def test_resume_in_fresh_python_process(service, actors):
    result = service.start(actors['alice'], 'Return ORD-1001')
    code = """
import json, sys
from support.storage import Actor, SupportStore
from support.service import SupportService
store = SupportStore(sys.argv[1])
with store.connect() as db:
    row = db.execute("SELECT id AS user_id, username, tenant_id, role FROM users WHERE username='supervisor'").fetchone()
supervisor = Actor(**dict(row))
service = SupportService(store, sys.argv[2])
proposal = service.inspect(supervisor, sys.argv[3])['pause']
decision = {key: proposal[key] for key in ('proposal_id', 'proposal_digest')}
print(json.dumps(service.resume(supervisor, sys.argv[3], {**decision, 'approved': True})))
"""
    end = json.loads(subprocess.check_output([
        sys.executable, '-c', code, str(service.store.path), str(service.checkpoint_db), result['thread_id'],
    ], text=True))
    assert end['status'] == 'completed' and end['model_turns'] == 2 and len(end['evidence']) == 4
