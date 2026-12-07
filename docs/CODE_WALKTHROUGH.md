# Phase 1 code walkthrough

Follow `Can I return ORD-1001?` with the [graph export](graph.mmd) open. Seed the demo accounts and use the [README](../README.md) to start the application.

This walkthrough follows the original Phase 1 graph steps. The [Phase 3 worker](PHASE_3.md) executes accepted runs. [Phase 4](PHASE_4.md) adds proposal-bound simulated returns, and [Phase 5](PHASE_5.md) adds retrieval, cited policy answers, and safe FAQ caching.

```mermaid
sequenceDiagram
    participant C as Customer browser or CLI
    participant A as FastAPI and SupportService
    participant D as Application SQLite
    participant G as LangGraph
    participant K as Checkpoint SQLite
    participant S as Supervisor
    C->>A: POST /api/run with session cookie
    A->>D: Resolve actor and insert owning case
    A->>G: Initial state and server-derived case scope
    G->>D: Scoped read-only order tools
    G->>K: Save state and pending interrupt
    A-->>C: Case ID and waiting status
    S->>A: POST /api/resume with supervisor session
    A->>D: Check tenant and role
    A->>G: Command resume with server-derived supervisor ID
    G->>K: Record decision and completed state
    A-->>S: Completed case and scoped evidence
```

## 1. Authenticate and establish scope

[app.py](../app.py) validates the request and calls `current_actor()`. [Auth.authenticate()](../support/auth.py) hashes the session token from the HttpOnly cookie and looks up the unexpired session and its user. Authorization uses the database identity and current role.

[SupportService.start()](../support/service.py) validates the request, generates a UUID, and calls `SupportStore.create_case()`. The case belongs to the customer who opened it. The service sends `ToolContext(store, scope)` into the graph runtime. The case scope includes tenant and customer keys so a tool can query after its model call without receiving identity from the model.

## 2. Classify and investigate

[build_graph()](../support/graph.py) defines the state and edges. Triage classifies the request as `return`. The specialist sends an `AIMessage` with read-only tool proposals. A simplified proposal is shown below.

```json
{"name":"get_order","args":{"order_id":"ORD-1001"},"id":"call-1"}
```

The specialist node checks the tool name, validates arguments with the public Pydantic schema, and verifies that the order ID appeared in the request. The graph routes to `ToolNode`, which injects `ToolRuntime` from the server. [SupportStore.read_order()](../support/storage.py) queries by `tenant_id`, `customer_id`, and `id` together. The combination matters because both tenants have an ORD-1001. An unavailable order yields a generic result.

The specialist also asks for the demo policy and eligibility. Eligibility is an ordinary Python calculation based on delivery status, the delivery date, and whether the item was opened. `ToolNode` appends a matching `ToolMessage` for each call. The `record_evidence` node records the current batch, and the graph loops back to the specialist to produce a draft. Tracking uses `get_shipping_status`.

## 3. Review and pause

The review node checks that required tools succeeded before accepting a model verdict. An unavailable-order response is rendered deterministically. The review model checks the draft against tool evidence in Gemini mode. Scripted offline responses exercise the graph path, and the deterministic checks still run. A false factual claim can pass a model review, so evidence presence and schema validity alone offer limited assurance.

An eligible reviewed return reaches `human_approval`. It calls `interrupt()`, and LangGraph persists a pending task in the checkpoint database. The API returns the case ID and waiting status. An authorized same-tenant staff account can see workflow details. The supervisor also sees the approval controls.

## 4. Resume with server-derived authority

When a supervisor submits a decision, `SupportService.resume()` checks the case tenant and role before loading the checkpoint. It sets the supervisor ID from the authenticated actor and supplies the decision to `Command(resume=...)`. LangGraph re-enters the approval node from its beginning, and the resume value becomes the return value of `interrupt()`. No side effect occurs before the interrupt. Earlier model and tool nodes do not rerun in this approval flow.

The graph records the decision and publishes a fixed confirmation. Phase 1 ends at the demo decision. A repeated resume finds a completed case and returns 409. The tests resume an existing checkpoint from a separate Python interpreter and verify that the recorded decision carries the authenticated supervisor ID. [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)

## 5. Trace the boundaries

| What you inspect | Where to look |
| --- | --- |
| Tenant ownership and sessions | Application database tables in `support/storage.py` and `support/auth.py` |
| Workflow state and interrupted tasks | LangGraph checkpoint database via `SupportService.checkpointer()` |
| Case response | `SupportService.serialize()` projects fields by role |
| Triage model input | Instructions plus the current request |
| Specialist model input | Role instructions, selected case data, complete tool exchanges for the current turn, and allowed tool schemas |
| Reviewer model input | Role instructions, selected request context, draft, and bounded evidence with source IDs |

The current adapters receive these payloads from the context builders. [Phase 2](PHASE_2.md) explains how they are selected and budgeted and how a customer can continue a saved clarification.

To see runtime scope in action, track ORD-1001 as Alice and as Carol. Then try loading Alice's case as Carol. The order ID can be shared across tenants, while each case stays tied to its authenticated owner.
