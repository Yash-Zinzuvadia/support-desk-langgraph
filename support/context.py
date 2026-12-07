"""Build and budget the exact messages each model role can receive."""

import json
from dataclasses import dataclass
from math import ceil
from typing import Callable, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage

from . import prompts
from .schemas import Review, Routing, SupportState
from .tools import TOOLS, allowed_tool_names

Role = Literal['triage', 'specialist', 'reviewer']
TokenCounter = Callable[[str], int | None]
MAX_TOOL_BYTES = 3 * 1024
MAX_EVIDENCE_BYTES = 12 * 1024
MAX_DRAFT_BYTES = 4096


@dataclass(frozen=True)
class RoleBudget:
    """Allocate an application token ceiling between inputs and outputs."""

    total_tokens: int
    output_tokens: int

    @property
    def input_tokens(self) -> int:
        """Return the input allowance after reserving output space."""
        return self.total_tokens - self.output_tokens


ROLE_BUDGETS: dict[Role, RoleBudget] = {
    'triage': RoleBudget(4096, 384),
    'specialist': RoleBudget(8192, 1024),
    'reviewer': RoleBudget(6144, 512),
}


class ContextOverflow(ValueError):
    """Required context exceeded a token or byte budget."""


@dataclass(frozen=True)
class RoleContext:
    """A checked provider payload with a separate, content-free diagnostic."""

    messages: list[BaseMessage]
    data: dict
    tools: tuple
    role: Role
    budget: RoleBudget
    input_tokens: int
    count_method: str
    evidence_bytes: int
    omitted_history_turns: int

    def usage(self) -> dict:
        """Expose limits and counts without inputs, identifiers, or tool text."""
        return {
            'role': self.role,
            'prompt_version': prompts.PROMPT_VERSION,
            'input_tokens': self.input_tokens,
            'input_limit': self.budget.input_tokens,
            'reserved_output_tokens': self.budget.output_tokens,
            'count_method': self.count_method,
            'evidence_bytes': self.evidence_bytes,
            'omitted_history_turns': self.omitted_history_turns,
        }


def json_data(value) -> str:
    """Encode prompt data and tool results deterministically."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def byte_size(value: str) -> int:
    """Count UTF-8 bytes, including the full width of non-ASCII input."""
    return len(value.encode('utf-8', errors='replace'))


def _case_data(state: SupportState) -> dict:
    """Read only fields relevant to the current request and its known order."""
    return {'request': state['request'], 'intent': state['intent'], 'order_id': state['order_id']}


def _prior_turns(state: SupportState) -> list[str]:
    """Keep the opening request as context after an order-ID clarification."""
    turns = [message.content for message in state['messages']
             if isinstance(message, HumanMessage) and isinstance(message.content, str)]
    # Rejected answers to the order-ID question do not aid the next investigation.
    return turns[:1] if len(turns) > 1 else []


def _evidence(state: SupportState) -> list[dict]:
    """Select the latest observation per relevant tool and keep its provenance."""
    selected = {}
    allowed = allowed_tool_names(state['intent'])
    for entry in state['evidence']:
        if entry['tool'] in allowed:
            selected[entry['tool']] = {
                'tool': entry['tool'], 'source_id': entry['source_id'],
                'observed_at': entry['observed_at'], 'policy_version': entry['policy_version'],
                'result': entry['result'],
            }
    if byte_size(json_data(list(selected.values()))) > MAX_EVIDENCE_BYTES:
        raise ContextOverflow('Required evidence exceeds the total evidence byte budget.')
    return list(selected.values())


def _active_tool_rounds(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Keep complete tool exchanges since the current customer message."""
    start = next((index + 1 for index in reversed(range(len(messages)))
                  if isinstance(messages[index], HumanMessage)), len(messages))
    exchanges = messages[start:]
    pending = set()
    for message in exchanges:
        if isinstance(message, AIMessage) and message.tool_calls and not pending:
            pending = {call['id'] for call in message.tool_calls}
        elif isinstance(message, ToolMessage) and message.tool_call_id in pending:
            pending.remove(message.tool_call_id)
        else:
            raise ContextOverflow('Assistant and tool messages do not form a complete exchange.')
    if pending:
        raise ContextOverflow('Assistant and tool messages do not form a complete exchange.')
    return exchanges


def _pack(role: Role, instructions: str, data: dict, *, schemas: list,
          history=(), tool_round=(), tools=(), counter: TokenCounter | None = None) -> RoleContext:
    """Drop optional history first and reserve output before allowing generation."""
    budget = ROLE_BUDGETS[role]
    selected = list(history)
    evidence = data.get('evidence', [])
    # Both copies count toward the byte limit when an observation is in a ToolMessage too.
    evidence_bytes = (byte_size(json_data(evidence)) if evidence else 0) + sum(
        byte_size(message.content) for message in tool_round if isinstance(message, ToolMessage)
    )
    if evidence_bytes > MAX_EVIDENCE_BYTES:
        raise ContextOverflow('Required evidence exceeds the total evidence byte budget.')
    system = SystemMessage(content=f'{instructions}\nPrompt version {prompts.PROMPT_VERSION}.')

    while True:
        payload = {**data, 'prior_customer_turns': selected} if selected else data
        messages = [system, HumanMessage(content=json_data(payload)), *tool_round]
        wire_text = json_data([
            [message.model_dump(mode='json', exclude={'usage_metadata', 'response_metadata'}) for message in messages],
            schemas,
        ])
        framing = 24 + 8 * len(messages)
        estimate = ceil(byte_size(wire_text) / 3) + framing
        tokens, method = estimate, 'utf8_estimate'
        if estimate <= budget.input_tokens and counter is not None:
            measured = counter(wire_text)
            if type(measured) is int and measured > 0:
                tokens = max(estimate, measured + framing)
                method = 'gemini_text_count_with_estimated_framing'
        if tokens <= budget.input_tokens:
            return RoleContext(messages, payload, tuple(tools), role, budget, tokens, method,
                               evidence_bytes, len(history) - len(selected))
        if not selected:
            raise ContextOverflow(f'Required {role} input exceeds its token budget.')
        selected = selected[1:]


def build_triage_context(state: SupportState, counter: TokenCounter | None = None) -> RoleContext:
    """Provide the latest request and bounded prior customer prose to triage."""
    return _pack('triage', prompts.TRIAGE, {'request': state['request']},
                 history=_prior_turns(state), schemas=[Routing.model_json_schema()], counter=counter)


def build_specialist_context(state: SupportState, counter: TokenCounter | None = None) -> RoleContext:
    """Provide the active case, current evidence, and active-turn tool exchanges."""
    names = allowed_tool_names(state['intent'])
    tools = tuple(tool for tool in TOOLS if tool.name in names)
    schemas = [{**tool.tool_call_schema.model_json_schema(), 'name': tool.name,
                'description': tool.description} for tool in tools]
    return _pack('specialist', prompts.SPECIALIST, {**_case_data(state), 'evidence': _evidence(state)},
                 history=_prior_turns(state), tool_round=_active_tool_rounds(state['messages']),
                 schemas=schemas, tools=tools, counter=counter)


def build_reviewer_context(state: SupportState, counter: TokenCounter | None = None) -> RoleContext:
    """Provide the draft, relevant request, and source-tagged evidence for review."""
    return _pack('reviewer', prompts.REVIEW,
                 {**_case_data(state), 'draft': state['draft'], 'evidence': _evidence(state)},
                 history=_prior_turns(state), schemas=[Review.model_json_schema()], counter=counter)
