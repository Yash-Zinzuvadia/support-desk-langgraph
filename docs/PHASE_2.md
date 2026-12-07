# Phase 2. Model context and same-case clarification

Phase 2 makes the model's input explicit and bounded. It also lets a customer answer an order-ID question on the same saved case. Staff can inspect source IDs and model budget diagnostics. The server terminal emits a structured event for each application request.

## What changed

| Capability | What is implemented | Start reading here |
| --- | --- | --- |
| Context selection | Three functions build the messages and bound the input for triage, specialist, and reviewer. | [context.py](../support/context.py) |
| Routing | A clear tracking request has a direct route. Other requests use a typed intent result backed by Gemini or the offline keyword baseline. | [graph.py](../support/graph.py), [models.py](../support/models.py) |
| Evidence checks | Tool output is capped and reduced to known fields. Evidence keeps a source ID, observation time, and policy version when relevant. | [evidence.py](../support/evidence.py) |
| Follow-up | The owner can answer the current clarification after a restart. Each new question gets its own ID so a delayed reply cannot answer a newer question. | [service.py](../support/service.py), [app.py](../app.py) |
| Observability | The API returns an `X-Request-ID` and logs a matching JSON event. Staff can also inspect counts and source-tagged evidence for a case. | [observability.py](../support/observability.py), [service.py](../support/service.py) |

## Follow an actual case

1. Alice submits `I want a refund`. The graph classifies it as a return. Python sees that there is no order ID and saves the return intent and a pending question. The `clarify` node calls `interrupt()`. The response says `waiting_clarification`.
2. Alice replies with the order ID `ORD-1001`. The browser sends the case ID, question ID, and reply. The service checks the case owner and confirms this is the active question. LangGraph resumes the same thread using `Command(resume=...)`.
3. The clarification node restarts. It reads the reply, records the resolved order ID, and routes straight to the specialist. The return intent stays in structured state. Triage does not rerun.
4. The specialist receives the resolved order ID and a bounded view of the opening request. It proposes the relevant read-only tools. The graph checks names and arguments, and `ToolNode` runs them with the server's tenant and customer scope.
5. The graph records the tool observations. The specialist sees current evidence and the complete tool exchanges for this customer turn. It drafts a response. Python checks required evidence before review and checks again before acting on a positive review.
6. With fresh seed data, the case reaches the supervisor approval pause. A supervisor records the fictional approval as in Phase 1.

A reply must be a single order ID, such as `ORD-1001`. A bad reply gets a new question ID. Three bad replies escalate the case. A reply with a retired question ID receives HTTP 409. Another customer gets 404, and staff who can read the case get 403 when trying to answer for the customer.

## Exactly what the model receives

The following examples show abbreviated JSON for a fictional case. App controls and provenance stay in structured fields. Actual payload shape and role boundaries are asserted in [test_context.py](../tests/test_context.py). The redacted examples below use sample timestamps and tool-call IDs.

### Triage

The system message is a versioned classification prompt. Its user message contains the opening request. The output schema allows `tracking`, `return`, or `general` and a reason. Triage has no tools.

```json
{"request":"I want a refund"}
```

### Specialist

The system message sets investigation boundaries. The user message includes the current request, verified route, resolved order ID, selected evidence, and the opening request when it fits. A return allows three read-only tools. Tracking allows only the shipping-status tool.

```json
{
  "request": "ORD-1001",
  "intent": "return",
  "order_id": "ORD-1001",
  "prior_customer_turns": ["I want a refund"],
  "evidence": []
}
```

On the next specialist call, evidence includes the newest observation from each relevant tool. Complete tool exchanges since the current customer message follow the JSON message as native messages. The assistant calls and matching replies preserve the provider's IDs and continuation metadata. The builder escalates when those required exchanges exceed the budget.

```text
AIMessage(tool_calls=[get_order(order_id="ORD-1001", id="call-demo")])
ToolMessage(tool_call_id="call-demo", content="{... allowed order fields ...}")
```

### Reviewer

The reviewer gets the request, route, resolved order ID, proposed draft, and bounded evidence with source references. It can also receive the same opening turn when there is room. Its structured output contains an approval Boolean and a reason. It has no tools, raw tool transcript, or approval authority.

```json
{
  "request": "ORD-1001",
  "intent": "return",
  "order_id": "ORD-1001",
  "draft": "ORD-1001 is eligible to request a return. Human approval is required.",
  "evidence": [
    {
      "tool": "check_return_eligibility",
      "source_id": "order:ORD-1001",
      "policy_version": "demo-returns-v1",
      "observed_at": 1700000000,
      "result": {"order_id":"ORD-1001","eligible":true}
    }
  ]
}
```

The full reviewer payload for a return also includes the order and executable policy observations. Schema validity alone does not establish whether all wording is grounded.

## Budgets, privacy, and versioning

| Role | Total token budget | Reserved for output | Maximum input |
| --- | ---: | ---: | ---: |
| Triage | 4,096 | 384 | 3,712 |
| Specialist | 8,192 | 1,024 | 7,168 |
| Reviewer | 6,144 | 512 | 5,632 |

- The offline estimate uses serialized UTF-8 length plus framing overhead. The Gemini adapter can ask its tokenizer to count serialized text and keep the larger of that count plus estimated overhead or the local estimate. The staff view labels the method. Provider framing and schema serialization can differ, so these are application budget estimates. Gemini receives the role's output cap.
- A tool result has a 3 KiB text cap before checkpointing. Each model call has a 12 KiB evidence cap, including tool messages. Draft text has a 4,096-byte cap. The builder removes optional prose first. If required input or evidence still cannot fit, the graph escalates.
- Structured values such as intent, order ID, source IDs, and pending decisions stay separate from prose. There is no generated summary. Removing older prose cannot grant access or erase those fields. The model sees prepared data fields only. Session cookies, internal actor records, the full SQLite checkpoint, and supervisor notes stay on the server. The service removes explicitly labeled credential lines and the configured provider key from customer messages. That filter covers known patterns and is not general secret detection.
- Tool text is evidence. Prompt instructions live in the system message. An instruction inside an item label cannot add a tool to the allowlist or change its scope. Python also rejects observations that are too old, disagree, refer to a different order, or conflict with the executable policy. The current evidence age limit is ten minutes.
- The workflow and prompt versions are persisted. Completed older cases remain viewable by authorized users. Incompatible paused cases display a restart instruction and require a new case. This demo does not migrate old pending execution state.

## Run it and see the diagnostics

Start the app as shown in the [README](../README.md). In the browser, sign in as `alice`, submit `I want a refund`, and reply with `ORD-1001`. Then load the case as `agent` and expand **Model context budgets** or **Tool evidence**.

In a second PowerShell terminal, you can perform the same operations with the CLI. Substitute the IDs from the first response.

```powershell
.\.venv\Scripts\python.exe cli.py run "I want a refund"
.\.venv\Scripts\python.exe cli.py follow-up CASE_ID QUESTION_ID ORD-1001
.\.venv\Scripts\python.exe cli.py --user agent show CASE_ID
```

The CLI prints the request ID to stderr. Match it against a line in the server terminal. Each call gets its own request ID. The case ID ties together authorized calls on the same thread. The following shows the event shape at the end of Phase 2. The current API also includes a run ID and accepts queued submissions with HTTP 202. [Phase 3](PHASE_3.md)

```json
{"event":"http_request","request_id":"<request UUID>","route":"/api/follow-up","method":"POST","status":200,"duration_ms":12.34,"case_id":"<case UUID>"}
```

The duration above is illustrative. Request logs omit query strings, credentials, raw messages, and evidence text. This phase provides live HTTP request events and saved model-context diagnostics. Background job logs, live stage streaming, and aggregate monitoring belong to later phases.

## Verify and explain it in an interview

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

- [Context tests](../tests/test_context.py) cover role payloads, output reserves, mandatory overflow, evidence caps, expiry, conflict, lost prose, instruction-like tool text, and tenant isolation.
- [Follow-up tests](../tests/test_follow_up.py) cover reopening a saved pause, a stale or copied question ID, role checks, retry limits, version compatibility, and content-free request logs.
- [Workflow tests](../tests/test_workflow.py) verify that prepared payloads reach the adapter with role-specific output caps and that an eligible approval still resumes from a fresh Python process.

An interview explanation you can give after running the demo:

> I store case state and build each model prompt independently. A customer can resolve a missing field on the saved thread using an authenticated reply to the active question. The specialist sees scoped evidence and a complete tool exchange, while Python checks freshness, conflicts, and permissions. If required context cannot fit, the case escalates. The staff view shows the budget and counting method without exposing prompt content.

The offline verification validates application behavior. Live Gemini quality, document RAG, caching, and durable worker recovery require their own later implementation and tests.

Phase 2 passed 57 tests on Windows Python 3.12. CLI verification exercised authenticated follow-up, request IDs, and staff diagnostics over loopback HTTP. The Edge check exercised the mobile clarification form and the desktop staff budget panel.
