# Learn LangGraph through this project

## 1. What the three names mean

**Gemini is the model.** It generates language, classifies a request, and proposes tool calls. It does not execute your Python functions or operate a database just because it knows their names.

**LangChain provides model/tool building blocks and a higher-level agent framework.** Here we use its message types, tool decorator, model interface and Google integration. The package `langchain-core` supplies the core abstractions; `langchain-google-genai` supplies the Gemini adapter. We do not need the top-level `langchain` package or its high-level `create_agent()` helper for this custom graph.

**LangGraph is the orchestration framework.** We explicitly define what work can happen, which state it shares, how steps connect, and where execution pauses. The graph runtime applies updates, routes execution and interacts with a checkpointer. You can use LangGraph without LangChain; this project uses both because the LangChain components simplify model messages and tools.

Analogy to your backend work: a model adapter resembles an external API client, a tool resembles a service function, and a graph resembles an explicit stateful workflow coordinating those functions. These are analogies, not exact replacements for Django views or Celery workers.

## 2. Why use a graph here?

The original version orchestrated roles through `run()` and a nested specialist loop. We now represent those transitions as graph edges. The business requirements justify a branch for unsupported requests, a repeated model/tool cycle, review rejection and a checkpointed human pause.

LangGraph does not improve the model's intelligence by itself. Its benefit here is explicit execution and saved workflow state. For a one-call classifier, this graph would be unnecessary overhead.

## 3. State: the shared working record

Open `support/schemas.py` and find `SupportState`.

```python
class SupportState(TypedDict, total=False):
    request: str
    messages: Annotated[list[AnyMessage], add_messages]
    evidence: Annotated[list[dict], operator.add]
    draft: str
    review: dict
```

State is the data that flows between nodes. The actual file also includes routing, trace, counters, mode, decisions, error, answer and status. It is more than a chat transcript. The reviewer needs the draft and evidence; the human gate needs an eligible order; the UI needs status.

`TypedDict` describes the expected dictionary keys for typing; it does not automatically validate every value at runtime. `total=False` permits fields that appear only after a node produces them. We use Pydantic separately for runtime validation of routes, verdicts, human decisions and tool arguments.

## 4. Nodes: named units of work

A node is usually a function that receives current state and returns an update:

```python
def triage(state):
    result = backend.triage(build_triage_context(state))
    return {'intent': result.intent}
```

This is a simplified excerpt; the actual node validates results, catches failures and records an event.

`triage`, `specialist` and `review` are model-backed roles in Gemini mode. `tools` executes read-only calls, `record_evidence` collects their results, and `human_approval` pauses for a decision.

## 5. Edges: who runs next?

Open the bottom of `build_graph()`:

```python
graph = StateGraph(SupportState, context_schema=ToolContext)
graph.add_node('triage', triage)
graph.add_edge(START, 'triage')
graph.add_edge('tools', 'record_evidence')
graph.add_edge('record_evidence', 'specialist')
```

`StateGraph` builds the workflow. `add_node()` registers work. `add_edge()` sets a fixed transition. `START` and `END` are special entry/exit markers, not model roles.

A conditional edge chooses among allowed destinations:

```python
graph.add_conditional_edges(
    'specialist', after_specialist, ['tools', 'review', 'escalate']
)
```

The routing function reads state. Pending tool calls go to `tools`; a completed draft goes to `review`; a failure goes to `escalate`. These routing decisions are Python logic, not an additional model call.

The loop is `specialist → tools → record_evidence → specialist`. The specialist counter caps model calls and the recursion limit caps graph steps. A single graph step can execute multiple tools.

## 6. Reducers: how are updates merged?

Most fields use replacement. Returning `{'draft': 'New answer'}` replaces the old draft.

Lists sometimes need accumulation. Returning `{'messages': [new_message]}` should preserve prior context. `add_messages` merges messages by their IDs, appending new ones and updating existing ones when IDs match. It is more precise than plain list concatenation.

`operator.add` concatenates new evidence and trace lists. Each node returns only its new entries for these fields. Returning the whole accumulated list would append old entries again. This is an easy interview bug to explain.

## 7. LangChain messages and tool calling

The specialist history uses:

| Type | Meaning |
|---|---|
| `SystemMessage` | Role instructions, supplied at invocation time |
| `HumanMessage` | Original customer request |
| `AIMessage` | Model reply: text and/or structured `tool_calls` |
| `ToolMessage` | Function result tied to a tool-call ID |

In `models.py`:

```python
self.model.bind_tools(context.tools).invoke(
    context.messages, max_output_tokens=context.budget.output_tokens,
)
```

`bind_tools()` makes tool schemas available to the model API. It does not run them. It is a model configuration step; `.invoke()` makes the call. Function descriptions come from docstrings; parameter schemas come from the Pydantic tool schemas.

A model might return a call like:

```python
{'name': 'get_order', 'args': {'order_id': 'ORD-1001'}, 'id': 'call-123'}
```

The graph routes to `ToolNode`. The result returns as a `ToolMessage` with `tool_call_id='call-123'`. With that history, the model can ask for more facts or draft the answer. Keeping the full `AIMessage` preserves metadata required by some model providers.

## 8. @tool and ToolNode

In `tools.py`, `@tool(args_schema=ScopedOrderInput)` wraps a Python function as a LangChain tool. Its definition includes a name, description, input schema, and invocation interface.

The graph registers `ToolNode` directly as `tools`. Its tool wrapper caps result size and limits the fields that reach `ToolMessage`. The following `record_evidence` node records bounded results and source IDs for review.

`ToolNode` can execute multiple calls from one model turn concurrently. These tools are independent reads and the service caps concurrency at two. Put a tool with dependencies in a later turn or an explicitly ordered graph step.

The service resolves the case's tenant and customer through authenticated application records. It passes that scope in `ToolContext`, which `ToolNode` injects through `ToolRuntime`. The graph validates the model's arguments separately and rejects extra fields. The model-facing order schema contains only `order_id`, and the SQL query uses both owner keys as well.

## 9. Structured output and Pydantic

Triage returns `Routing`; review returns `Review`. In `models.py`:

```python
self.model.with_structured_output(Review, method='json_schema').invoke(messages)
```

This configures a structured response instead of free-form prose. Pydantic validates allowed route values, the Boolean verdict, and other constraints. `StrictBool` rejects strings such as `"yes"`. `extra='forbid'` rejects unexpected fields where validation occurs.

Schema validation checks shape and types, not truth. `approved=True` can be valid JSON and still be the wrong decision. That is why the graph also checks required evidence and why production needs evaluated behavior.

The specialist uses tool binding; the reviewer uses structured output without investigation tools. Their permissions and contexts differ even though the configured base model is the same.

## 10. Compilation and invocation

```python
compiled = graph.compile(checkpointer=saver)
compiled.invoke(initial_state(request, mode), config, context=ToolContext(store, scope))
```

Compilation builds the runnable graph and checks graph structure. `invoke()` executes the workflow until completion or a pause. The [Phase 3 worker](PHASE_3.md) invokes the graph while the browser polls its run status.

`get_state(config)` reads the saved state and next scheduled nodes. It does not generate a new model reply.

## 11. Checkpoints, SQLite and thread_id

`SqliteSaver` writes graph checkpoints to a local SQLite file. The graph is reconstructed for a service operation, but its execution state is read from the database.

```python
config = {'configurable': {'thread_id': thread_id}, 'recursion_limit': 40, 'max_concurrency': 2}
```

The thread ID locates checkpoints for one support case. In `SupportService`, inspect and resume first authorize that ID against a case row in the application database. A copied UUID grants no access on its own.

A checkpointer provides thread-scoped workflow persistence. A cross-thread long-term memory store is a different feature; we do not implement one here. The graph saves state between execution steps, not after every Python line.

Tests sometimes use `InMemorySaver` for speed. The running app uses `SqliteSaver` so a stopped process does not erase paused runs.

## 12. interrupt and Command: human in the loop

The approval node contains:

```python
decision = interrupt({'question': 'Approve this fictional return request?', ...})
```

The `...` abbreviates the serializable order and question fields. On first execution, LangGraph pauses. The service reads the pending interrupt and returns. Only an authenticated supervisor in the case's tenant receives the decision panel.

On a later HTTP request:

```python
graph.invoke(Command(resume=recorded.model_dump()), config, context=ToolContext(store, scope))
```

The service builds `recorded` from the validated decision and authenticated supervisor ID. Resume uses the same thread ID and checkpoint file. The paused node restarts from its beginning, then the resume value becomes `decision` at the matching interrupt call. Validation and finalization follow.

Do not perform a payment, send an email or append an external record before the interrupt unless repeat execution is safe and deliberately handled. Do not swallow the interrupt with a broad exception handler inside the node. Our node has no such side effects; its trace update happens after the human decision.

Human approval is separate from the LLM review. The LLM checks a proposed response, and a supervisor decides whether to approve the exact persisted proposal. [Phase 4](PHASE_4.md) explains how an approved proposal can create a simulated return in SQLite.

## 13. Current scope

The application runs on one host with one worker. [Phase 2](PHASE_2.md) covers context budgeting and clarification. [Phase 3](PHASE_3.md) explains job deadlines, retries, and restart recovery. [Phase 4](PHASE_4.md) covers simulated actions. [Phase 5](PHASE_5.md) follows a policy answer through `ToolNode`, review, and generation-aware cache reuse.

The model roles form a controlled multi-agent workflow. The specialist's tool selection is the clearest agent loop. More roles would add complexity and API cost without improving this learning objective.
