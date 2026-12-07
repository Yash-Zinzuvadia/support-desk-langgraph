"""Collect bounded, sourced tool facts and check them before publishing answers."""

import json
import time

from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from .context import MAX_TOOL_BYTES, byte_size, json_data
from .knowledge import return_document_matches
from .knowledge_answers import KB_TOOL, SearchResult, check_policy_draft
from .schemas import SupportState
from .tools import ORDER_UNAVAILABLE, POLICY, POLICY_VERSION, allowed_tool_names, return_eligible

MAX_EVIDENCE_AGE_SECONDS = 600
TOOL_FAILURE = {'error': 'Tool execution failed.'}
FIELDS = {
    'get_shipping_status': ('order_id', 'item', 'status'),
    'get_order': ('order_id', 'item', 'status', 'days_since_delivery', 'opened'),
    'get_return_policy': tuple(POLICY),
    'check_return_eligibility': ('order_id', 'eligible'),
}
FIELD_TYPES = {
    'order_id': (str,), 'item': (str,), 'status': (str,), 'days_since_delivery': (int, type(None)),
    'opened': (bool,), 'return_window_days': (int,), 'requires_unopened': (bool,),
    'requires_delivered': (bool,), 'rule': (str,), 'eligible': (bool,),
}


def bound_tool_result(request, execute):
    """Keep only known result fields and cap tool text before checkpointing it."""
    message = execute(request)
    if not isinstance(message, ToolMessage):
        return message
    content = message.content
    result = TOOL_FAILURE
    if isinstance(content, str) and byte_size(content) <= MAX_TOOL_BYTES:
        try:
            raw = json.loads(content)
        except ValueError:
            raw = None
        name = request.tool_call['name']
        fields = FIELDS.get(name, ())
        if isinstance(raw, dict) and raw.get('error') == ORDER_UNAVAILABLE:
            result = {'error': ORDER_UNAVAILABLE}
        elif name == KB_TOOL:
            try:
                result = SearchResult.model_validate(raw).model_dump(exclude_unset=True)
            except ValidationError:
                pass
        elif isinstance(raw, dict) and fields and all(field in raw and type(raw[field]) in FIELD_TYPES[field] for field in fields):
            result = {field: raw[field] for field in fields}
    elif isinstance(content, str):
        result = {'error': 'Tool result exceeded the byte limit.'}
    return ToolMessage(content=json_data(result), tool_call_id=message.tool_call_id,
                       name=message.name, status=message.status)


def record_evidence(state: SupportState) -> dict:
    """Pair the most recent ToolMessages with their calls and attach source IDs."""
    batch = []
    for message in reversed(state['messages']):
        if not isinstance(message, ToolMessage):
            break
        batch.append(message)
    calls = {call['id']: call for call in state['messages'][-len(batch) - 1].tool_calls}
    observed_at = int(time.time())
    evidence = []
    for message in reversed(batch):
        call = calls[message.tool_call_id]
        name = call['name']
        order_id = call['args'].get('order_id')
        result = json.loads(message.content)
        source_id = (f'knowledge:generation:{result.get("generation", "unavailable")}' if name == KB_TOOL
                     else f'order:{order_id}' if order_id else 'policy:demo-returns')
        version = POLICY_VERSION if name in {'get_return_policy', 'check_return_eligibility'} else None
        evidence.append({'tool': name, 'result': result, 'source_id': source_id,
                         'tool_call_id': message.tool_call_id, 'observed_at': observed_at,
                         'policy_version': version})
    return {'evidence': evidence, 'trace': [{'node': 'tools', 'detail': 'Recorded tool evidence.'}]}


def unavailable_order(state: SupportState) -> bool:
    """Recognize a scoped denial from the primary order tool."""
    primary = 'get_shipping_status' if state['intent'] == 'tracking' else 'get_order'
    return any(entry['tool'] == primary and entry['result'].get('error') == ORDER_UNAVAILABLE
               for entry in state['evidence'])


def knowledge_result(state: SupportState) -> dict:
    """Get the current search envelope without relying on model-supplied citations."""
    return next((entry['result'] for entry in reversed(state['evidence']) if entry['tool'] == KB_TOOL), {})


def eligible_order(state: SupportState) -> str | None:
    """Return the already-checked eligible order for the approval node."""
    return next((entry['result']['order_id'] for entry in state['evidence']
                 if entry['tool'] == 'check_return_eligibility' and entry['result'].get('eligible') is True), None)


def evidence_issue(state: SupportState, *, require_all: bool = True) -> str | None:
    """Check age, consistency, policy version, and required coverage in Python."""
    expected = allowed_tool_names(state['intent'])
    facts = {}
    now = time.time()
    for entry in state['evidence']:
        name, result = entry['tool'], entry['result']
        if name not in expected:
            continue
        if not -1 <= now - entry['observed_at'] <= MAX_EVIDENCE_AGE_SECONDS:
            return 'Required evidence is stale.'
        if name in facts and facts[name] != result:
            return 'Tool observations conflict.'
        facts[name] = result
        if name in {'get_return_policy', 'check_return_eligibility'} and entry['policy_version'] != POLICY_VERSION:
            return 'The return policy version changed.'
        if 'error' in result:
            continue
        if name == 'get_return_policy' and result != POLICY:
            return 'Policy evidence conflicts with the executable rules.'
        if name not in {'get_return_policy', KB_TOOL} and result.get('order_id') != state['order_id']:
            return 'Tool evidence refers to a different order.'

    if unavailable_order(state):
        return None
    if any('error' in result for result in facts.values()):
        return 'A required tool could not provide usable evidence.'
    if require_all and not expected.issubset(facts):
        return 'Required successful tool evidence is missing.'
    if search := facts.get(KB_TOOL):
        passages = search['passages']
        if search['overflow']:
            return 'Required policy evidence exceeds the retrieval limit.'
        if not passages:
            return 'No applicable policy evidence was found.'
        if state['intent'] == 'return' and not (
                len(passages) == 1 and return_document_matches(passages[0], POLICY, POLICY_VERSION)):
            return 'Published return policy conflicts with the executable rules.'
        if state['intent'] == 'policy' and any(
                passage['topic'] == 'returns' and passage['answerable']
                and not return_document_matches(passage, POLICY, POLICY_VERSION) for passage in passages):
            return 'Published return policy conflicts with the executable rules.'
        if state['intent'] == 'policy' and not any(passage['answerable'] for passage in passages):
            return 'The matched passages are not approved for answers.'
        if (state['intent'] == 'policy'
                and len({passage['text'] for passage in passages if passage['answerable']}) > 1):
            return 'Multiple passages could answer the question. Human review is needed.'
        if require_all and state['intent'] == 'policy' and not check_policy_draft(state['draft'], search):
            return 'The draft must cite and quote an eligible passage from this case.'
    order = facts.get('get_order')
    eligibility = facts.get('check_return_eligibility')
    if order is not None and eligibility is not None and eligibility['eligible'] is not return_eligible(order):
        return 'Eligibility evidence conflicts with the order facts.'
    return None
