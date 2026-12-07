"""Build the support workflow and route each model call through its own context."""

import json
import re
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.prebuilt import ToolNode
from langgraph.runtime import Runtime
from langgraph.types import Overwrite, interrupt
from pydantic import ValidationError

from . import prompts, tools
from .context import (
    MAX_DRAFT_BYTES, ContextOverflow, build_reviewer_context, build_specialist_context,
    build_triage_context, byte_size,
)
from .evidence import bound_tool_result, eligible_order, evidence_issue, knowledge_result, record_evidence, unavailable_order
from .knowledge import Knowledge, answer_config, current_return_reference
from .knowledge_answers import FAQ_QUERIES, KB_TOOL, check_policy_draft, faq_query, render_policy_answer
from .run_errors import RetryableProviderError, RunStopped
from .returns import ReturnBlocked, ReturnWorkflow
from .schemas import WORKFLOW_VERSION, RecordedDecision, Review, Routing, SupportState
from .tools import TOOLS, TOOL_INPUTS, ToolContext, allowed_tool_names

MAX_MODEL_TURNS = 6
MAX_TOOLS_PER_TURN = 4
MAX_FOLLOWUPS = 3
ORDER_ID = re.compile(r'\bORD-[0-9]{1,28}\b', re.I)


def event(node, detail, context=None):
    """Create a checkpoint trace entry with optional content-free budget data."""
    entry = {'node': node, 'detail': detail}
    if context is not None:
        entry['context_usage'] = context.usage()
    return [entry]


def failure(node, message, context=None):
    """Store a safe failure reason for the escalation edge."""
    return {'error': message, 'trace': event(node, message, context)}


def order_ids(text: str) -> set[str]:
    """Extract syntactically supported order IDs from a customer message."""
    return {match.upper() for match in ORDER_ID.findall(text)}


def clarification_question() -> dict:
    """Create a new replay-resistant ID for a pending order-ID question."""
    return {'clarification_id': str(uuid4()),
            'question': 'Please provide your order ID, for example ORD-1001.'}


def clear_tracking_request(request: str) -> bool:
    """Use a local shortcut for a single explicit tracking request."""
    return bool(re.fullmatch(
        r'(?:please\s+)?(?:track(?:\s+order)?|where\s+is(?:\s+order)?)\s+ORD-[0-9]{1,28}[?.]?',
        request.strip(), re.I,
    ))


def tool_error(_: Exception) -> str:
    """Translate execution failures into a small, customer-safe tool result."""
    return json.dumps({'error': 'Tool execution failed.'})


def resume_values(response):
    """Separate the queue run ID from a reply or decision."""
    if isinstance(response, dict) and 'run_id' in response:
        return response['value'], {'run_id': response['run_id']}
    return response, {}


def build_graph(backend, checkpointer=None, *, guard=None, commerce=None):
    """Register graph nodes and connect their conditional transitions."""
    tool_node = ToolNode(TOOLS, handle_tool_errors=tool_error, wrap_tool_call=bound_tool_result)
    counter = getattr(backend, 'count_context_tokens', None)

    def check_running():
        """Honor the worker's deadline, cancellation, and shutdown checks."""
        if guard is not None:
            guard()

    def count_tokens(text):
        """Check the run budget on both sides of provider token counting."""
        check_running()
        result = counter(text)
        check_running()
        return result

    token_counter = count_tokens if counter is not None else None

    def triage(state):
        """Identify the route and determine whether a known order ID is missing."""
        check_running()
        context = None
        try:
            if clear_tracking_request(state['request']):
                result = Routing(intent='tracking', reason='Explicit tracking request.')
                method = 'explicit'
            elif faq_query(state['request']) in FAQ_QUERIES:
                result = Routing(intent='policy', reason='Exact curated FAQ.')
                method = 'curated_faq'
            else:
                context = build_triage_context(state, token_counter)
                result = Routing.model_validate(backend.triage(context))
                check_running()
                method = 'offline' if state['mode'] == 'demo' else 'semantic'
        except ContextOverflow as error:
            return failure('triage', str(error))
        except (RetryableProviderError, RunStopped):
            raise
        except Exception:
            return failure('triage', 'Triage failed. Check model configuration and access.', context)
        requires_order = result.intent in {'tracking', 'return'}
        order_id = next(iter(order_ids(state['request'])), None) if requires_order else None
        pending = clarification_question() if requires_order and order_id is None else None
        return {'intent': result.intent, 'order_id': order_id, 'pending_question': pending,
                'trace': event('triage', {'intent': result.intent, 'method': method,
                                        'missing_order_id': pending is not None}, context)}

    def general(_state):
        """Give an in-scope example without investigating unsupported requests."""
        check_running()
        return dict(answer='I can help with fictional order tracking, returns, and store policies. Try: Can I return ORD-1001?',
                    status='completed', trace=event('general', 'Out of scope; no specialist tools needed.'))

    def clarify(state):
        """Wait for the case owner to provide the requested order ID."""
        check_running()
        response, run = resume_values(interrupt({'kind': 'clarification', **state['pending_question']}))
        attempts = state['followups'] + 1
        updates = {**run, 'messages': [HumanMessage(content=response)], 'request': response, 'followups': attempts}
        if ORDER_ID.fullmatch(response):
            return {**updates, 'order_id': response.upper(), 'pending_question': None,
                    'trace': event('clarify', 'Order ID provided.')}
        if attempts >= MAX_FOLLOWUPS:
            return {**updates, 'pending_question': None, **failure('clarify', 'Clarification limit reached.')}
        return {**updates, 'pending_question': clarification_question(),
                'trace': event('clarify', 'An order ID is still required.')}

    def specialist(state):
        """Build the allowed context, validate proposals, and save a bounded draft."""
        check_running()
        if state['model_turns'] >= MAX_MODEL_TURNS:
            return failure('specialist', 'Specialist model-turn budget exceeded.')
        issue = evidence_issue(state, require_all=False)
        if issue:
            return failure('specialist', issue)
        context = None
        try:
            context = build_specialist_context(state, token_counter)
            response = backend.specialist(context)
            check_running()
        except ContextOverflow as error:
            return failure('specialist', str(error))
        except (RetryableProviderError, RunStopped):
            raise
        except Exception:
            return failure('specialist', 'Specialist call failed. Check model configuration and access.', context)
        if not isinstance(response, AIMessage) or response.invalid_tool_calls:
            return failure('specialist', 'Specialist produced an invalid model response.', context)
        calls = response.tool_calls
        if len(calls) > MAX_TOOLS_PER_TURN or len({call['id'] for call in calls if call.get('id')}) != len(calls):
            return failure('specialist', 'Specialist exceeded the tool-call limit or used duplicate IDs.', context)
        allowed = allowed_tool_names(state['intent'])
        searches = sum(call['name'] == KB_TOOL for call in calls)
        if searches > 1 or (searches and knowledge_result(state)):
            return failure('specialist', 'Use one bounded policy search for this investigation.', context)
        for call in calls:
            if call['name'] not in allowed:
                return failure('specialist', 'Specialist requested a tool outside this route.', context)
            try:
                TOOL_INPUTS[call['name']].model_validate(call['args'])
            except ValidationError:
                return failure('specialist', 'Specialist supplied invalid tool arguments.', context)
            if 'order_id' in call['args'] and call['args']['order_id'] != state['order_id']:
                return failure('specialist', 'Tool requested an order ID outside the current request.', context)
        finish = str(response.response_metadata.get('finish_reason', '')).upper()
        if finish in {'MAX_TOKENS', 'SAFETY', 'RECITATION'}:
            return failure('specialist', 'Specialist response was incomplete or blocked.', context)
        # Keep the AIMessage intact so Gemini can associate its signatures with tool results.
        update = dict(messages=[response], model_turns=state['model_turns'] + 1,
                      trace=event('specialist', {'tool_count': len(calls)}, context))
        if not calls:
            draft = response.text.strip()
            if not draft or byte_size(draft) > MAX_DRAFT_BYTES:
                return failure('specialist', 'Specialist draft is empty or exceeds its byte limit.', context)
            update['draft'] = draft
        return update

    def review(state):
        """Check mandatory facts in Python before asking the model to review."""
        check_running()
        context = None
        issue = evidence_issue(state)
        if issue:
            result = Review(approved=False, reason=issue)
        elif unavailable_order(state):
            result = Review(approved=True, reason='Use the scoped order-unavailable response.')
        else:
            try:
                context = build_reviewer_context(state, token_counter)
                result = Review.model_validate(backend.review(context))
                check_running()
            except ContextOverflow as error:
                return failure('review', str(error))
            except (RetryableProviderError, RunStopped):
                raise
            except Exception:
                return failure('review', 'Review call failed or returned an invalid verdict.', context)
            if result.approved and (issue := evidence_issue(state)):
                result = Review(approved=False, reason=issue)
        return dict(review=result.model_dump(), error=issue or '',
                    trace=event('review', {'approved': result.approved}, context))

    def prepare_return(state, runtime: Runtime[ToolContext], config: RunnableConfig):
        """Save the exact eligible action before offering the approval interrupt."""
        check_running()
        context = runtime.context
        try:
            proposal = ReturnWorkflow(context.store).prepare(
                config['configurable']['thread_id'], context.scope, state['order_id'], state['evidence'],
            )
        except ReturnBlocked as error:
            return failure('prepare_return', str(error))
        return {'return_proposal': proposal, 'trace': event('prepare_return', 'Proposal recorded.')}

    def cached_policy(state, runtime: Runtime[ToolContext], config: RunnableConfig):
        """Serve an eligible FAQ hit only after the same release checks as a new answer."""
        check_running()
        context = runtime.context
        hit = Knowledge(context.store).use_cached(config['configurable']['thread_id'], context.scope,
                                                  state['request'], answer_config(state['mode'], state['prompt_version']))
        if hit is None:
            return {'knowledge_cache': 'miss', 'trace': event('cached_policy', 'No eligible shared FAQ hit.')}
        return {'knowledge_cache': 'hit', 'knowledge_generation': hit['generation'],
                'answer': hit['answer'], 'status': 'completed', 'trace': event('cached_policy', 'Released reviewed FAQ hit.')}

    def release_policy(state, runtime: Runtime[ToolContext], config: RunnableConfig):
        """Publish a reviewed quote or restart once after a concurrent catalog change."""
        check_running()
        context = runtime.context
        result = knowledge_result(state)
        passage = check_policy_draft(state['draft'], result)
        if passage is None:
            return failure('release_policy', 'The draft could not be grounded in case evidence.')
        released = Knowledge(context.store).publish_answer(
            config['configurable']['thread_id'], context.scope, state['request'],
            answer_config(state['mode'], state['prompt_version']), result, passage,
        )
        if released:
            return {'answer': released['answer'], 'status': 'completed', 'knowledge_generation': released['generation'],
                    'trace': event('release_policy', 'Released reviewed policy answer.')}
        if state.get('knowledge_retries', 0):
            return failure('release_policy', 'Policy changed during both attempts. Try again with a new case.')
        return {'knowledge_retries': 1, 'evidence': Overwrite([]), 'draft': '',
                'messages': [RemoveMessage(id=REMOVE_ALL_MESSAGES), HumanMessage(content=state['request'])],
                'trace': event('release_policy', 'Catalog changed. Repeating the search and review once.')}

    def after_cached_policy(state):
        """Finish an authorized hit or generate a reviewed answer on a miss."""
        return END if state['status'] == 'completed' else 'specialist'

    def after_policy_release(state):
        """Repeat investigation only after a recognized stale release."""
        if state.get('error'):
            return 'escalate'
        return END if state['status'] == 'completed' else 'specialist'

    def human_approval(state, runtime: Runtime[ToolContext], config: RunnableConfig):
        """Pause an eligible return and record the authenticated supervisor decision."""
        check_running()
        proposal = state['return_proposal']
        decision, run = resume_values(interrupt({**proposal, 'kind': 'return_approval',
                                                'question': 'Approve this simulated full-order return?'}))
        result = RecordedDecision.model_validate(decision)
        context = runtime.context
        try:
            ReturnWorkflow(context.store).decide(config['configurable']['thread_id'], context.scope, proposal, result)
        except ReturnBlocked as error:
            return {**run, **failure('human_approval', str(error))}
        return dict(**run, human_decision=result.model_dump(), trace=event('human_approval', 'Decision recorded.'))

    def execute_return(state, runtime: Runtime[ToolContext], config: RunnableConfig):
        """Execute an approved action through the simulator and keep its receipt."""
        check_running()
        context = runtime.context
        try:
            return_id = ReturnWorkflow(context.store, commerce).execute(
                config['configurable']['thread_id'], context.scope, state['return_proposal'], run_id=state.get('run_id'),
            )
        except ReturnBlocked as error:
            return failure('execute_return', str(error))
        return dict(return_id=return_id, trace=event('execute_return', 'Simulated return receipt recorded.'))

    def finalize(state, runtime: Runtime[ToolContext]):
        """Publish the reviewed result or the fixed confirmation of a demo decision."""
        check_running()
        if state.get('return_id'):
            answer = f"Supervisor approved the return. Simulated return {state['return_id']} was created. No refund was issued."
        elif 'human_decision' in state:
            answer = f"The supervisor declined the return for {state['order_id']}. No refund was issued."
        else:
            issue = evidence_issue(state)
            if issue:
                return dict(status='escalated', answer=escalation_answer, **failure('escalate', issue))
            if unavailable_order(state):
                answer = 'That order is unavailable for this customer. Please check the ID.'
            elif state['intent'] == 'return':
                passage = knowledge_result(state)['passages'][0]
                context = runtime.context
                with context.store.connect() as db:
                    db.execute('BEGIN')
                    current = current_return_reference(db, context.scope, passage, tools.POLICY, tools.POLICY_VERSION)
                if not current:
                    return dict(status='escalated', answer=escalation_answer,
                                **failure('finalize', 'The published return policy changed.'))
                answer = f"{state['order_id']} is not eligible to request a return.\n\n{render_policy_answer(passage)}"
                return dict(answer=answer, status='completed', knowledge_reference=passage,
                            trace=event('finalize', 'Final answer published.'))
            else:
                answer = state['draft']
        return dict(answer=answer, status='completed', trace=event('finalize', 'Final answer published.'))

    escalation_answer = 'This request needs human support. No refund was issued.'

    def escalate(state):
        """Give a safe customer answer and retain the internal reason."""
        check_running()
        reason = state.get('error') or state.get('review', {}).get('reason', 'Review rejected the draft.')
        answer = reason if state.get('return_proposal') and state.get('error') else escalation_answer
        if state.get('intent') == 'policy':
            answer = 'I could not verify a current policy answer. Please contact support or open a new case.'
        return dict(answer=answer, status='escalated', trace=event('escalate', reason))

    def after_triage(state):
        """Route to scope help, clarification, investigation, or escalation."""
        if state.get('error'):
            return 'escalate'
        if state['pending_question']:
            return 'clarify'
        if state['intent'] == 'policy':
            return 'cached_policy'
        return 'general' if state['intent'] == 'general' else 'specialist'

    def after_clarify(state):
        """Repeat the pending question only while the case has attempts left."""
        if state.get('error'):
            return 'escalate'
        return 'clarify' if state['pending_question'] else 'specialist'

    def after_specialist(state):
        """Send validated calls to ToolNode and drafts to review."""
        if state.get('error'):
            return 'escalate'
        return 'tools' if state['messages'][-1].tool_calls else 'review'

    def after_review(state):
        """Gate publication and the approval branch on usable evidence."""
        if state.get('error') or not state['review']['approved']:
            return 'escalate'
        if state['intent'] == 'policy':
            return 'release_policy'
        return 'prepare_return' if state['intent'] == 'return' and not unavailable_order(state) and eligible_order(state) else 'finalize'

    def after_prepare(state):
        """Offer the supervisor a saved proposal only after preparation succeeds."""
        return 'escalate' if state.get('error') else 'human_approval'

    def after_decision(state):
        """Start execution only for a recorded approval."""
        if state.get('error'):
            return 'escalate'
        return 'execute_return' if state['human_decision']['approved'] else 'finalize'

    def after_execution(state):
        """Publish a receipt or stop on a deterministic action block."""
        return 'escalate' if state.get('error') else 'finalize'

    graph = StateGraph(SupportState, context_schema=ToolContext)
    for name, node in [('triage', triage), ('general', general), ('clarify', clarify),
                       ('specialist', specialist), ('tools', tool_node), ('record_evidence', record_evidence),
                       ('review', review), ('cached_policy', cached_policy), ('release_policy', release_policy),
                       ('prepare_return', prepare_return), ('human_approval', human_approval),
                       ('execute_return', execute_return), ('finalize', finalize),
                       ('escalate', escalate)]:
        graph.add_node(name, node)
    graph.add_edge(START, 'triage')
    graph.add_conditional_edges('triage', after_triage, ['general', 'clarify', 'specialist', 'cached_policy', 'escalate'])
    graph.add_conditional_edges('clarify', after_clarify, ['clarify', 'specialist', 'escalate'])
    graph.add_conditional_edges('specialist', after_specialist, ['tools', 'review', 'escalate'])
    graph.add_edge('tools', 'record_evidence')
    graph.add_edge('record_evidence', 'specialist')
    graph.add_conditional_edges('review', after_review, ['prepare_return', 'finalize', 'release_policy', 'escalate'])
    graph.add_conditional_edges('cached_policy', after_cached_policy, [END, 'specialist'])
    graph.add_conditional_edges('release_policy', after_policy_release, [END, 'specialist', 'escalate'])
    graph.add_conditional_edges('prepare_return', after_prepare, ['human_approval', 'escalate'])
    graph.add_conditional_edges('human_approval', after_decision, ['execute_return', 'finalize', 'escalate'])
    graph.add_conditional_edges('execute_return', after_execution, ['finalize', 'escalate'])
    for node in ['general', 'finalize', 'escalate']:
        graph.add_edge(node, END)
    return graph.compile(checkpointer=checkpointer)


def initial_state(request, mode='demo'):
    """Start a versioned thread with one customer message and empty evidence."""
    return SupportState(workflow_version=WORKFLOW_VERSION, prompt_version=prompts.PROMPT_VERSION,
                        request=request, mode=mode, messages=[HumanMessage(content=request)],
                        evidence=[], trace=[], followups=0, model_turns=0, status='running', error='')
