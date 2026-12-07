# Explain and demonstrate the project confidently

## What you can say after studying and running it

“I built an authenticated support desk for tracking and fictional returns. FastAPI resolves the user, and SQLite stores case ownership. LangGraph routes between triage, scoped tool calls, and answer review. Eligible cases pause until a same-tenant supervisor decides. I can stop the process, restart it, and resume the case from a separate SQLite checkpoint store.”

Since this is a guided project, be honest if asked about authorship: “I implemented and studied this as a guided learning project, then ran the scenarios and modified the workflow myself.” Do not claim independent production delivery, production users or live Gemini testing until you have actually done those things. Understanding and demonstrating a small project is stronger than overstating its size.

## A 30-second answer to “Have you used LangGraph?”

“Yes, I used it in a support-workflow prototype. I defined shared state, registered triage, specialist and review nodes, and used conditional edges for routing. The specialist loops through ToolNode until it has enough information to answer. Eligible return requests pause with interrupt(), and I resume the saved thread using Command(resume=...). SQLite stores the checkpoints, so a paused request can survive an app restart.”

## A two-minute demonstration

1. Sign in as `alice` and submit `Can I return ORD-1001?` in offline mode. Scripted responses exercise the actual graph, tools, and databases.
2. Copy the case ID. Try loading it as `bob` to show the ownership check.
3. Sign in as `agent` to inspect the eligibility evidence without decision controls.
4. Restart the server to demonstrate persistence. Load the same ID as `supervisor`, inspect the proposal fingerprint and expiry, and approve.
5. Show the simulated receipt and its audit events. Compare the specialist turn count before and after. The approval node restarts, and the earlier investigation stays checkpointed. [Phase 4](PHASE_4.md)
6. Ask the same shipping FAQ twice to show citation and cache reuse. Publish a replacement, repeat the question, and compare the catalog generation and policy version. Explain why an in-flight draft cannot write to the obsolete generation. [Phase 5](PHASE_5.md)
7. Stage a mixed PDF, inspect its native and OCR passages, and answer with the scanned page citation. Compare lexical, dense, and hybrid results on the labeled fixture and identify where live model measurements are still needed. [Phase 6](PHASE_6.md)
6. Sign back in as `alice` and run `Where is ORD-1002?`. Tracking completes after checking shipping status.
7. If you have already verified your API key locally, repeat one case in Gemini mode. Explain that tool selection and wording can differ.

If internet or quota fails during the interview, show offline execution and state clearly that it uses simulated model responses. Do not represent a deterministic trace as a live LLM run.

## Likely questions

**What is LangGraph?**
A framework/runtime for stateful workflows and agents. In this project it controls execution steps, conditional routing, the tool loop and checkpointed human pauses.

**How does LangChain differ?**
LangChain provides model/tool integrations and higher-level agent abstractions. I use its core message/tool interfaces and Gemini adapter, while defining orchestration explicitly with LangGraph. LangGraph does not require the top-level LangChain package.

**What is the state?**
The graph's working record: request, messages, evidence, draft, review verdict, human decision, trace, counters and status. Nodes read it and return partial updates.

**Why do you need reducers?**
To define merge behavior. The message reducer keeps conversation turns; list reducers append new evidence and trace events. Ordinary fields such as draft use replacement.

**What is a conditional edge?**
A route chosen by Python from current state. For example, a specialist response with tool calls goes to ToolNode, while a draft goes to review.

**Where is the agent loop?**
The cycle is specialist → `ToolNode` → `record_evidence` → specialist. The model proposes tools and receives their results. Conditional edges control the order of roles and the route out of the loop.

**Are all nodes agents?**
No. Three nodes represent model-backed roles in Gemini mode; tools, finalization, escalation and approval perform execution or control functions. General-support routing returns a fixed scope response.

**Are there three Gemini models or processes?**
No. Three logically distinct roles use different prompts and contexts with the same configured model. Their workflow is sequential because later steps depend on earlier results. ToolNode can run independent calls from one turn concurrently.

**Why not just use one agent?**
One tool-using agent would be a reasonable simpler solution for this small domain. The role split demonstrates distinct contexts and a review stage. The clearest need for LangGraph is the explicit branches and saved human approval. I would measure whether role separation improves quality enough to justify cost and latency.

**What does bind_tools do?**
It configures the model request with tool names, descriptions and argument schemas. It does not execute Python. ToolNode executes requested functions and returns ToolMessages linked to the original call IDs.

**Does the prompt need the complete tool JSON?**
No. The model API receives schemas through tool binding. The role prompt gives guidance about when and why to use those tools; it does not replace tool registration.

**What is structured output?**
An expected machine-readable response schema. Triage produces a validated intent and reason; review produces a Boolean verdict and reason. Schema validation catches invalid shapes/types but not factual mistakes.

**How are permissions enforced?**
A session cookie resolves to a database user. `SupportStore.case_scope()` checks case ownership before inspection or resume. For tool execution the service supplies the case's tenant and customer in `ToolContext`. The model can propose an order ID from the request, and `SupportStore.read_order()` applies the case scope in SQL. Decision endpoints also require a supervisor role in the same tenant.

**How does persistence work?**
One SQLite file holds business records and case permissions. `SqliteSaver` stores workflow snapshots in a separate SQLite file. A service operation checks the case row first and uses its thread ID to look up the workflow. The tests resume a paused case from a separate Python interpreter. A crash between writes to those files can leave a case without a usable checkpoint.

**Does this mean the model itself remembers?**
The application stores state and builds role-specific, budgeted payloads on each call. Triage receives the request. The specialist receives the resolved case fields, selected evidence, complete tool exchanges for the current turn, and allowed tool schemas. Review receives the request, draft, and evidence. Phase 2 shows how older prose can be omitted while authoritative fields remain available. [Phase 2](PHASE_2.md)

**What happens on resume?**
The paused node restarts. At its interrupt, the resume value becomes available. The node records the decision on the exact proposal. An approval goes to a separate action node. There are no writes before the interrupt in the approval node.

**Why is human approval different from review?**
The LLM review checks whether a proposed answer is supported. The supervisor approves or declines a specific, expiring proposal. The simulator rechecks permissions and current facts before committing a fictional return.

**How do you keep retries from duplicating a return?**
The action has a stable idempotency key. The simulator commits one receipt per key and enforces one full-order return per tenant and order. If the worker crashes after that commit, recovery reads the existing receipt and records the outcome. The subprocess test kills the worker at exactly that point.

**How does this relate to stateless APIs?**
The request does not depend on a previous HTTP connection staying alive. A later request identifies its case with a thread ID and loads persisted state. The workflow has state in storage; the HTTP layer can handle independent requests. This local server uses a simple lock and SQLite, so it is not a horizontally scaled production architecture.

**What if the model loops forever?**
The specialist has a six-turn budget and a per-turn tool-call cap. LangGraph also has a recursion limit. Hitting the explicit budget escalates rather than repeatedly calling the model.

**What happens when review rejects the answer?**
The graph publishes a fixed human-support suggestion. It does not publish the rejected draft as the answer or retry rewriting it. A future bounded correction branch could be evaluated separately.

**How would you evaluate it?**
Create labeled cases for routing, tool selection, arguments, access violations, eligibility answers and reviewer decisions. Measure final-answer correctness, false review approvals/rejections, latency, tokens and cost. Current automated tests cover mechanics and deterministic failures, not a scored live-model benchmark.

**Is it production-ready?**
It is a single-host prototype with fictional data, loopback HTTP, local login and admission limits, one worker, and a SQLite commerce simulator. Production deployment would require HTTPS, stronger operational controls, and live quality evaluation. [Interview walkthrough](INTERVIEW_WALKTHROUGH.md)

**Where would RAG fit?**
If policies were a large changing document collection, a retrieval tool could return relevant policy passages with citations. The current policy is small and structured, so a deterministic policy tool is sufficient. Do not claim RAG or a vector database in this implementation.

**Where would Celery fit?**
Potentially around asynchronous API-triggered runs when requests are long-running, with shared production checkpoint storage and explicit job lifecycle. Celery manages jobs; LangGraph manages workflow state/transitions. Neither automatically replaces the other.

## Practice until you can do these without reading

- Point to `StateGraph`, each role, the loop edge, the interrupt and the resume call.
- Explain the difference between an AIMessage tool request and a ToolMessage result.
- Predict which requests need a human decision and why.
- Explain why thread ID is not customer identity.
- Change the return window and observe the route change in a new case.
- Add a new read-only `get_shipping_estimate` tool, bind/register it, and explain the input schema. This is an exercise; it is not included as an existing feature.
- Run the tests and explain what a passing offline suite does and does not establish.

| Concept | Code | Evidence in tests |
| --- | --- | --- |
| Tenant and case isolation | `SupportStore.case_scope()`, `SupportService.inspect()` | `test_cross_scope_denial_before_checkpoint_read` |
| Tool scope supplied by application code | `ToolContext`, `ScopedOrderInput`, `read_order()` | `test_tool_schema_keeps_runtime_private`, `test_same_order_id_can_exist_in_two_tenants` |
| Reducer and tool-call correlation | `SupportState.messages`, `record_evidence` | `test_reducer_retains_message_roundtrip` |
| Supervisor authority and replay | `SupportService.resume()`, `human_approval` | `test_run_and_resume_role_boundaries`, `test_resume_in_fresh_python_process` |

## Study order if time is limited

Spend roughly 15 minutes running scenarios, 20 minutes reading `build_graph()` and `schemas.py`, 15 minutes following tools/model messages, and 10 minutes practising pause/restart/resume. Then rehearse the short answer above in your own words. Run a live Gemini case before describing live provider compatibility as verified.
