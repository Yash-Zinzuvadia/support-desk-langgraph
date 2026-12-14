# Retail Operations Intelligence case workflow implementation plan

All seven approved implementation phases are complete. The [Phase 7 explainer](docs/PHASE_7.md) records verification and remaining operational limits. The [architecture extension](#proposed-architecture-extension) retains the target design, including follow-on ideas beyond the local implementation.

## Project before Phase 1

The existing browser and CLI drive a real LangGraph `StateGraph` with triage, a specialist and `ToolNode` loop, review, and human approval. `SqliteSaver` persists checkpoints, and `Command(resume=...)` resumes an interrupted approval. The same graph runs with scripted offline responses or Gemini. The current approval path displays a simulated confirmation.

- [`support/service.py`](support/service.py) runs requests synchronously under a process-local lock. A thread ID is enough to inspect or resume a case, and responses expose broad checkpoint details.
- [`support/tools.py`](support/tools.py) uses a fixed demo identity, in-memory orders, and an unversioned policy. Return eligibility is already calculated in Python.
- [`support/models.py`](support/models.py) uses different role prompts. The specialist receives the accumulated message list, and the reviewer receives the accumulated evidence. Neither has an explicit context budget.
- [`tests/test_workflow.py`](tests/test_workflow.py) covers the existing scripted workflow, HTTP behavior, and resume in a fresh process. Python 3.12 and SQLite FTS5 were confirmed locally. The inspected interpreter lacks the project dependencies, so this planning pass did not run the suite.

## Target architecture and trust boundaries

The browser or CLI authenticates to FastAPI. The API checks ownership and persists a run. One bounded local worker invokes LangGraph, which routes between triage, a specialist with scoped tools, and review. The customer sees the reviewed answer or a safe workflow status. An eligible return goes through a persisted proposal, an authenticated supervisor decision, and a simulated commerce action. A separate ingestion workflow publishes searchable policy versions for the specialist to retrieve when needed.

Application SQLite owns identity, cases, orders, knowledge sources, runs, approvals, actions, and audit events. The maintained LangGraph SQLite checkpointer owns workflow snapshots. Writes across the two files require reconciliation after failure because each database commits independently. Enable foreign keys, a busy timeout, and WAL where appropriate. Use short transactions and release them before calling a model, embedding API, or simulated external service, or waiting for a human.

At the API and tool boundaries, server-derived identity controls access. Model outputs propose tool calls and drafts. Typed inputs, allowlists, scoped queries, timeouts, and evidence checks constrain what those proposals can do. Retrieved passages and user messages are untrusted data. Python controls eligibility, approval, and action execution. Provider secrets stay outside graph state, model messages, browser responses, and trace exports.

LangGraph makes conditional routes, the tool loop, and approval replay explicit. A direct retrieval-and-answer pipeline or a single agent would be a reasonable starting point for a read-only FAQ product. This single-host design uses SQLite without mandatory Docker, PostgreSQL, Redis, Celery, or a vector service. Discuss those systems and patterns such as MCP, planning agents, supervisors, and long-term memory where they help explain tradeoffs.

References for implementation include [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts), [LangChain tools and runtime context](https://docs.langchain.com/oss/python/langchain/tools), [SqliteSaver](https://reference.langchain.com/python/langgraph.checkpoint.sqlite/SqliteSaver), [SQLite WAL](https://sqlite.org/wal.html), and [SQLite foreign keys](https://sqlite.org/foreignkeys.html).

## Phase 1. Authenticated SQLite core

- **Objective.** Put the existing tracking and return workflows behind an authenticated ownership boundary.
- **Features.** Add FastAPI, maintained password hashing, sessions, and seeded customers, agents, and supervisors across two tenants. Store cases, orders, and shipping facts in SQLite. Keep browser and CLI entry points with authorized, role-specific responses. Keep the existing approval pause as a supervisor-only decision demo. Verify framework compatibility and produce a reproducible lock for the supported local environment.
- **Dependencies.** Existing graph and SQLite checkpointer. Establish the baseline offline test run first. Preserve the legacy checkpoint file and document the treatment of historical threads that have no authenticated ownership record.
- **Acceptance criteria.** An authenticated customer can track an owned order and run eligible and ineligible return examples offline. Authorized cases remain accessible after restart. A supervisor can decide an eligible case in their scope.
- **Tests.** Login, input validation, tracking, unavailable orders, eligible and ineligible returns, restart persistence, guessed thread IDs, cross-user and cross-tenant access, unauthorized approval, malformed tool calls, and model-supplied identity arguments.
- **Concepts to learn.** `StateGraph`, state, reducers, nodes, conditional edges, structured outputs, and server-derived runtime context. [FastAPI security and password hashing](https://fastapi.tiangolo.com/tutorial/security/oauth2-jwt/) · [LangGraph tool runtime](https://reference.langchain.com/python/langgraph.prebuilt/tool_node/ToolRuntime)

**Verified on Windows Python 3.12.** The original suite passed 27 tests. The Phase 1 suite passed 41 tests. CLI tracking passed over loopback HTTP, and Edge verified the customer, agent, and supervisor flows, including reopening a case at mobile width. See the [README](README.md) and [Phase 1 walkthrough](docs/CODE_WALKTHROUGH.md) for commands and implementation details.

## Phase 2. Explicit context engineering and same-case follow-up

- **Objective.** Make the input to every model role small, auditable, and scoped to the current case.
- **Features.** Add readable `build_triage_context`, `build_specialist_context`, and `build_reviewer_context` functions in `support/context.py`. Select relevant same-case history and authorized evidence. Keep authoritative facts, open questions, source references, and pending decisions in distinct records. Start with bounded history and no generated summaries. Any later summary would be derived data outside authorization and business decisions. Version prompts and state, keep source and policy identifiers, preserve instruction/data boundaries, and keep required provider tool-call/result pairs intact. Use typed routing for supported intents and add basic request correlation. Document the actual inputs with inspectable, redacted examples for all three roles.
- **Dependencies.** Phase 1's access checks and structured tools. Use model-appropriate token counting where it covers the submitted payload. Label offline counts and uncovered portions as estimates. Account for tool and response schemas and provider framing. Enforce output caps alongside input and evidence budgets.
- **Acceptance criteria.** A follow-up can resolve a same-case clarification. Each role receives only its documented fields. When required evidence cannot fit, the graph narrows the selection, asks for clarification, or escalates. Older prose can expire from the context while decision-critical facts and open questions remain available.
- **Tests.** Actual adapter inputs, input overflow and output reservation, oversized tool outputs, stale and conflicting structured facts, loss of older history without loss of authoritative records, untrusted instruction-like text, direct injection, and isolation across cases, users, and tenants. Phase 5 extends these tests to retrieved documents.
- **Concepts to learn.** Model context versus graph state, `AIMessage` and `ToolMessage` pairing, token budgets, provenance, and checkpointed history versus cross-thread memory. [Gemini token counting](https://ai.google.dev/gemini-api/docs/tokens) · [LangChain Gemini adapter](https://docs.langchain.com/oss/python/integrations/chat/google_generative_ai)

**Verified on Windows Python 3.12.** The Phase 2 suite passed 57 tests. The CLI followed a clarification on the same case and printed the request ID. Edge exercised the customer reply and staff context diagnostics. See the [Phase 2 explainer](docs/PHASE_2.md) for the workflow, limits, examples, and test mapping.

## Phase 3. Durable jobs and restart recovery

- **Objective.** Decouple graph execution from the browser request and recover interrupted work on one host.
- **Features.** Return run IDs and execute jobs with one bounded SQLite-backed worker. Persist claims, attempts, deadlines, cancellations, and terminal outcomes. Use a database invariant for one active run per case. Define what happens to additional messages during a run. Bound provider/tool execution, classify retryable errors, and apply limited exponential backoff with jitter. Reconcile job status with the checkpoint after a restart. A stale claim can be recovered only when the previous execution cannot overlap it.
- **Dependencies.** Phases 1–2, including authenticated case operations and versioned state. Use the job row as the durable dispatch record.
- **Acceptance criteria.** Accepted jobs survive a browser disconnect and a process restart. A graph waiting for a supervisor releases the worker. A case has at most one active execution. Cancellation, expiry, and exhausted retries have explicit outcomes.
- **Tests.** Simultaneous submissions, active-case messages, duplicate claims, worker restart, stale claims, throttling, timeouts, retry limits, cancellation, expiry, and terminal failures.
- **Concepts to learn.** Durable queue claims, retry classes, backoff, replay, and single-host SQLite concurrency.

**Verified on Windows Python 3.12.** The Phase 3 suite passed 71 tests, including fresh-process recovery before and after a saved checkpoint. The CLI verified immediate run IDs, live status polling, and same-tenant queue counts over HTTP. See the [Phase 3 explainer](docs/PHASE_3.md).

## Phase 4. Proposal-bound approval and simulated returns

- **Objective.** Execute an eligible simulated return only after an authorized supervisor approves its exact proposal.
- **Features.** Persist scoped proposals with validated parameters, source and policy versions, expiry, and an integrity identifier before approval. Bind decisions to the supervisor and proposal. Recheck authorization, proposal integrity, and mutable order and policy facts before execution. Require fresh approval for material changes. Persist downstream idempotency keys and actual simulated commerce outcomes, with approval and action audit events.
- **Dependencies.** Phase 3's durable execution and the existing LangGraph interrupt/resume mechanism.
- **Acceptance criteria.** An approved proposal creates exactly one simulated return record even if work is delivered again. Declined, stale, expired, or materially changed proposals cannot execute under the original decision. The final answer reflects the persisted outcome.
- **Tests.** Unauthorized approval, decline, duplicate submissions and resumes, expired and changed proposals, simulated service failures, and process failure after simulated downstream success but before local completion.
- **Concepts to learn.** What code reruns after `interrupt()`, how `Command(resume=...)` restores progress, and why durable downstream idempotency and reconciliation are needed alongside checkpoints. [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)

**Verified on Windows Python 3.12.** The Phase 4 suite passed 84 tests. Subprocess crashes after simulator commit recovered one saved receipt, including cancellation before recovery. The CLI demonstrated a simulated lost response and retry. Edge verified the proposal fingerprint, approval, receipt, and audit view. See the [Phase 4 explainer](docs/PHASE_4.md).

## Phase 5. Grounded policy answers with offline retrieval

- **Objective.** Deliver the complete offline path from policy ingestion to a reviewed, cited answer with generation-aware caching.
- **Features.** Ingest controlled UTF-8 TXT and Markdown into versioned chunks through a separate pipeline. Track status, source metadata, and SHA-256 hashes. Add a typed, read-only `search_knowledge_base` tool, bind it to the specialist, and run it through `ToolNode`. Filter by scope, status, version, and applicability before selecting FTS5 results. Return bounded passages with document and chunk IDs, version, title, location, URL where applicable, and ranking score. Add atomic catalog updates and a reviewed FAQ cache scoped to the catalog generation. Seed current, outdated, public, restricted, and injection-test documents across returns, shipping, warranty, FAQs, and escalation.
- **Dependencies.** Phase 1's authorization, Phase 2's context builders and fallback routes, and Phase 4's policy-aware return proposals.
- **Acceptance criteria.** Tracking uses structured tools without a knowledge search. The specialist can choose retrieval for policy questions. Policy-dependent answers require applicable evidence and citations from the current case. Returns combine policy passages, order facts, and deterministic eligibility. Missing evidence triggers a bounded correction, clarification, abstention, or escalation. Material conflicts with executable rules escalate.
- **Tests.** Tool selection, distinct tracking and policy paths, skipped retrieval, relevant passages, invalid citations, unsupported claims, missing or conflicting evidence, unauthorized and obsolete document exclusion, indirect injection, and retrieval overflow with required facts. Prove that a cache hit passes the current access and applicability checks, that activation invalidates old entries, and that a late draft cannot repopulate the old generation.
- **Concepts to learn.** Ingestion versus runtime retrieval, FTS5, policy effective dates, evidence provenance, and the difference between citation validation and claim support. [SQLite FTS5](https://sqlite.org/fts5.html)

**Verified on Windows Python 3.12.** The Phase 5 suite passed 102 tests. The tests demonstrated tenant-scoped publication making 4,000 old cache rows ineligible, rollback if publication cannot save its refresh records, scheduled applicability, and bounded regeneration when review races with publication. The live local CLI verified a cache hit, source update, lazy refresh, South tenant isolation, and withdrawal. See the [Phase 5 explainer](docs/PHASE_5.md).

## Phase 6. Complete ingestion and live hybrid retrieval

- **Objective.** Support the remaining formats and add measurable dense and hybrid retrieval to the same tool.
- **Features.** Add text PDF, mixed and scanned PDF, DOCX, uploaded HTML, PNG and JPEG, explicitly permitted web-page URLs, and small FAQ-style CSV and XLSX. Extract native table rows with header and source location. Run bounded local OCR for image text and scan regions, with explicit quality and missing-runtime states. Preserve page, section, sheet, header, and row references as applicable. Bound fetch destinations, redirects, bytes, and time. Keep fetched scripts and spreadsheet formulas from executing. Persist real Gemini embeddings in SQLite with model, dimensions, and processing metadata. Use NumPy cosine similarity for bounded exact scans and reciprocal rank fusion with FTS5. Stage replacement versions before activation and reuse unchanged chunk embeddings only when compatible.
- **Dependencies.** Phase 5's document, ingestion, and citation contracts. Verify parser and provider dependencies against the Windows runtime.
- **Acceptance criteria.** Each supported format yields inspectable chunks or an explicit error. The OCR-enabled path extracts and cites text from labeled scan fixtures. Low-quality passages and ambiguous table values await review. A failed update preserves a still-approved and applicable version. Withdrawn content stays out of candidate selection even if the replacement fails. Compare lexical, dense, and hybrid results on a labeled corpus, with live and offline results identified separately.
- **Tests.** Every format, extraction limits, scanned files, ingestion failures, forbidden URL destinations and redirects, nonexecuted formulas, unchanged and partial re-ingestion, deletion, incompatible embedding metadata, scoped ranking, and retrieval latency and relevance.
- **Concepts to learn.** Chunking, embeddings, exact-scan search, rank fusion, version activation, and when corpus scale justifies a vector index. [Gemini embeddings](https://ai.google.dev/gemini-api/docs/embeddings)

**Verified on Windows Python 3.12.** The suite passed 141 tests. Real Tesseract 5.4 extracted page and image text from PDF, DOCX, PNG, and JPEG fixtures. The offline labeled comparison exercised lexical, dense, and hybrid ranking. The Gemini adapter's SDK contract was tested with stubbed responses. Live evaluation requires a local API key. See the [Phase 6 explainer](docs/PHASE_6.md).

## Phase 7. Operability, evaluation, and interview walkthrough

- **Objective.** Make the application easy to start, inspect, benchmark, and demonstrate.
- **Features.** Add authenticated SSE with reconnect, rate and active-run limits, redacted structured logs and trace export, provider usage and estimated costs, and readiness checks. Add CI and verify Windows setup and optional Docker packaging. Document migrations, seed data, backup and retention, version compatibility, failure recovery, and deployment limits. Finish `docs/HLD.md`, focused LLD diagrams and contracts, architecture decisions, and `docs/INTERVIEW_WALKTHROUGH.md` with a 30-second introduction, two-minute architecture explanation, five-minute demo, and concept-to-code-to-test map.
- **Dependencies.** Phases 1–6. Keep deterministic CI independent of provider credentials and require live credentials only for the explicitly labeled live evaluation.
- **Acceptance criteria.** A clean local setup runs the offline demo. Event feeds expose authorized progress and reviewed answers. Report actual commands, timings, evaluation results, and remaining gaps. The interview walkthrough includes exercises for document ingestion and update, strategy comparison, tool message tracing, authorization, restart during approval, and duplicate action prevention.
- **Tests.** SSE authorization, reconnect and event redaction, rate and active-run limits, clean startup, shutdown, and demo smoke test. Evaluate routing, tool selection, retrieval, grounding, and review on labeled cases. Run optional live-Gemini checks when configured.
- **Concepts to learn.** Checkpoints versus audit records, trace correlation, usage versus estimated cost, operational limits, and how to describe the tradeoffs of the implementation.

**Verified on Windows Python 3.12.16.** The full suite passed 149 tests. A clean environment installed 78 locked packages and ran offline cases. The ten-case evaluation passed all five grading checks per case with zero provider calls. The repo includes Windows and Ubuntu CI configuration and optional container packaging. Hosted CI, Docker, and live Gemini were outside local verification. See [Phase 7](docs/PHASE_7.md) and the [interview walkthrough](docs/INTERVIEW_WALKTHROUGH.md).

## Proposed role budgets and local demo targets

The following are proposed application ceilings. Output reserves reduce the available input, and a configured provider's limits may require tighter budgets.

| Role | Total / reserved output | Inputs |
| --- | ---: | --- |
| Triage | 4,096 / 384 tokens | Versioned routing instructions, current request, minimal same-case clarification context |
| Specialist | 8,192 / 1,024 tokens | Versioned role instructions, current request, relevant same-case turns, scoped facts, bounded tool results, tool schemas, and complete tool-call/result pairs as required |
| Reviewer | 6,144 / 512 tokens | Versioned review instructions, current request, draft, and selected evidence with source IDs and policy versions |

Start with 3 KiB per tool result and 12 KiB of evidence per model input, subject to the role's tighter token budget. Keep private identity claims, unrelated records, secrets, and the full checkpoint outside model inputs. Treat evidence as incomplete if a needed fact cannot fit.

| Metric | Initial target |
| --- | --- |
| Warm offline workflow with an idle queue | Under 1 second p95 |
| Local retrieval over up to 2,000 eligible chunks, excluding the embedding API call | Under 100 ms p95 |
| Combined API and worker memory | Under 512 MiB RSS |
| Local concurrency check | Five authenticated clients against one worker, with queue wait measured separately |

Report actual measurements with the workload, corpus size, and environment. Label estimates and simulated behavior where they appear.

## Proposed architecture extension

**Review status.** The local implementation includes authenticated tracking, same-case clarification, bounded model inputs, durable runs and SSE, proposal-bound simulated returns, versioned retrieval and caching, OCR, a configured Gemini vector index, redacted staff traces, and separate offline and live evaluation entry points.

### Runtime and ownership

```text
Customer / support staff → FastAPI → durable case job → LangGraph
                                                      → triage → scoped tools → review → answer
                                                                              → supervisor → simulated action
Authorized operator → ingestion job → staged source version → publish + advance catalog generation
Scoped retrieval and answer cache ← active catalog, source versions, and generation in SQLite
```

Keep the application database as the authority for source visibility, jobs, approved versions, answer-cache records, and audit events. Keep graph snapshots in the separate checkpoint database. Put the active catalog, its generation, and the refresh-job row in the same application database transaction. Use short SQLite transactions and perform parsing, OCR, embeddings, model calls, and simulated downstream calls outside them. Recovery between application records and graph checkpoints uses reconciliation. [SQLite isolation](https://sqlite.org/isolation.html) · [SQLite WAL](https://sqlite.org/wal.html) · [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence)

The proposed SQLite records are a source registry, immutable source revisions with effective ranges, staged chunks and embeddings, a current catalog generation per tenant, reviewed FAQ cache entries with evidence references, jobs, and audit events. A source revision identifies the ingested input. The tenant catalog generation identifies the set of revisions and visibility rules that a query could have seen. Both are needed to explain an answer.

### Semantic routing and grounded answers

- Start with case state, validated identifiers, and explicit supported routes. Route clear tracking requests directly to the structured order tool. Use structured semantic classification for ambiguous natural-language requests and policy questions. Online Gemini and the offline baseline will share route contracts. The deterministic offline baseline will have its own labeled results.
- Return a typed intent and missing fields. If a message spans multiple intents or remains ambiguous, take a bounded clarification step. Keep tool eligibility and authorization deterministic. A score or model opinion cannot grant access. Compare the semantic classifier with the baseline on paraphrases, mixed intents, ambiguous inputs, and out-of-scope requests. Report per-route outcomes and the clarification rate.
- Search the knowledge base for authorized, applicable policy evidence. Filter by tenant, audience, source validity, and effective date before selecting results. Start with FTS5, then measure what bounded dense retrieval and rank fusion add. Keep current policy, policy as of the order date, and rules used for a return distinct. Cite the source version and location. Escalate when extracted policy disagrees with executable rules on a material term.
- Give each role a budgeted context with explicit allowed fields. Keep case history, structured facts, and retrieved passages in distinct fields. Treat passages as data, validate citations against the selected evidence, and abstain or escalate when the evidence cannot support the answer. Record source versions, route, and relevant configuration versions so staff can explain what happened. [SQLite FTS5](https://sqlite.org/fts5.html) · [Gemini embeddings](https://ai.google.dev/gemini-api/docs/embeddings) · [LangChain tool runtime](https://docs.langchain.com/oss/python/langchain/tools)

### Real-world document ingestion

Run authorized ingestion jobs independently of customer requests. Retain the source identity and raw content hash. Extract into typed blocks with origin and location, chunk and index a staged version, then gate publication on extraction quality and operator-authorized policy metadata. Track the source revision and desired candidate version so an older job finishing late cannot take over the active catalog. Store the parser, OCR, chunking, and embedding configurations used for each build. Reuse embeddings for unchanged normalized chunks within the permitted scope when the embedding configuration is identical.

| Input | Proposed extraction and citation |
| --- | --- |
| TXT, Markdown, HTML, approved web pages | Extract sections and links, strip active content, and cite heading or URL and version. Use explicit source allowlists and bounded fetching. Schedule checks for configured remote sources and record the last successful verification. |
| Text PDF | Extract by page. Group well-formed tables into rows that retain header, unit, and row labels, with page and table references. Flag layouts where headers or values cannot be paired reliably. |
| Mixed or scanned PDF, PNG, JPEG | OCR only image-based pages or regions that need it. Use bounded page rendering and a local Tesseract subprocess. Retain page or image-region references and mark OCR provenance. Use quality checks and review for ambiguous values. |
| DOCX | Extract headings, paragraphs, and tables in reading order. Preserve table headers and row references. Attach native captions or OCR text for embedded images to their source location. |
| CSV and XLSX | Preserve headers, sheets, and row references. Index curated FAQ or policy rows. Treat spreadsheet formulas as inert input, and accept cached values for evidence only through an explicit reviewed rule. |

Set limits on upload size, decompression, page count, image pixels, OCR language, time, and extracted text. Parse in a bounded worker or subprocess, where applicable. A document with unreadable policy numbers or ambiguous table structure goes to review before activation. Text within images is in scope. Complex scanned tables, handwritten notes, and interpreting unlabeled charts need dedicated fixtures and a measured quality gate before they can supply authoritative evidence. A configured OCR runtime is required for the OCR path. [Tesseract quality guidance](https://tesseract-ocr.github.io/tessdoc/ImproveQuality.html) · [pdfplumber table extraction](https://github.com/jsvine/pdfplumber) · [python-docx document API](https://python-docx.readthedocs.io/en/latest/api/document.html) · [openpyxl reader flags](https://openpyxl.readthedocs.io/en/stable/api/openpyxl.reader.excel.html)

### RAG answer caching and source changes

**Design example.** A tenant's shipping policy changes from five business days to three. Answers produced under the old policy immediately become ineligible for current questions when the new version is published. The application can refresh popular questions lazily and in the background without making correctness depend on a large invalidation job.

1. **Cache a narrow class of answers.** Start with reviewed, standalone FAQs backed entirely by broadly visible policy evidence within one tenant. A key includes tenant, audience, exact normalized question or an approved FAQ identifier, language, applicability dimensions, catalog generation, and answer/retrieval configuration versions. Locale, region, date rules, and other material qualifiers stay in the key. Exclude conversation-specific answers, order data, approval and transaction decisions, unsupported answers, and restricted evidence from the shared answer cache. Use semantic routing to pick a workflow. A shared cache hit requires an exact key or a curated FAQ equivalence.
2. **Store provenance and expiry.** Save the reviewed answer with source version and chunk IDs, the generation the retrieval read, and configuration versions. Expire it at the earlier of its TTL or the next relevant catalog time boundary, including a scheduled policy it has yet to cite. Validate current access and source applicability on a hit. Use dependency records for impact analysis, audit, and refresh prioritization.
3. **Stage, verify, publish.** Extract and index the proposed replacement outside the publication transaction. Confirm the staged revision is still the desired one and passes quality checks. In one short transaction, activate it, advance the tenant's monotonic catalog generation, and insert a durable refresh job. Affected cache rows become unreachable for current queries through the generation check. Deletions, scope changes, and emergency withdrawals advance the same generation. A known-invalid policy is withdrawn immediately, even if its replacement is still processing. If a candidate build fails and the existing policy remains approved and applicable, the existing policy can continue serving.
4. **Check freshness again before release.** Re-read the generation, applicability, and authorization in a fresh database operation before releasing a new RAG answer or a cached result. A generation change during a model call discards the draft and permits one bounded reread and regeneration. Check the expected generation in the same transaction as any cache write or persisted answer publication decision. If the version keeps changing or evidence has been withdrawn, return a safe escalation or temporary-unavailability result. Treat delivery freshness as a point-in-time guarantee at the release check. Answers released before a concurrent change may already be in flight. Archived answers are historical and require current permission before inspection or replay.
5. **Refresh without a stampede.** The first eligible request for a new key can trigger recomputation. Use a unique refresh claim per generation and key to coalesce concurrent work. Warm only a bounded list of approved high-traffic FAQs, within rate and cost limits. Generate from current evidence and pass the normal review before saving. Keep old rows eligible only for authorized historical investigation during retention. Remove expired rows and purge revoked content according to the deletion policy. Browser responses continue to use `Cache-Control: no-store` for authenticated data.
6. **Use separate policies for each cache layer.** Reuse embeddings by normalized content hash and embedding configuration within scope. Key any retrieval cache by the same catalog generation and search configuration, and recheck citations and permissions. Keep the reviewed answer cache separate. Add retrieval caching only if measurements show a meaningful benefit after embedding and answer caching are in place.

One new document can change what a correct answer should say, even when it is absent from every old answer's citations. The tenant generation covers that case. Per-document dependencies help identify what to refresh, and TTL limits lifetime. Generation and access checks decide whether an answer is eligible now. If documents later come from a shared catalog, include both relevant generations. External changes only become enforceable once discovered, so track the last verified source version and verification age. For a strict authoritative source, suspend current answers if verification expires or the upstream publishes a change that needs review. [SQLite snapshot isolation](https://sqlite.org/isolation.html) · [HTTP cache directives](https://www.rfc-editor.org/rfc/rfc9111.html)

### Related failure cases and recovery

| Scenario | Planned response | Verification |
| --- | --- | --- |
| A newly added policy overrides a cached general answer | Advance the tenant generation and retrieve again on the next request. | Add a regional exception with no citation in the old answer. |
| Ingestion completes out of order or a candidate job crashes before activation | Require the expected source revision at activation. Resume valid staged work from its last successful stage. | Complete revision B before A and inject a crash before commit. |
| The catalog changes during generation or cache refresh | Reject stale publication and cache writes. Retry with current evidence within the run budget. | Pause a provider stub, publish a new version, and release the old result. |
| A policy takes effect overnight | Evaluate applicability with an explicit clock and cap cache expiry at the next relevant boundary. | Cross the boundary with a controlled clock without uploading another file. |
| A document is withdrawn, a role changes, or a tenant is deleted | Apply the access change before release, advance relevant visibility generations, and process purge separately. Redact revoked material from case replay and operational views. | Revoke access while a cached result and a running draft exist. |
| A scan misreads a policy number or loses its table header | Quarantine the candidate for human review, with the original page reference and reason. | Require review for a low-quality numeric fixture. |
| Embedding model, parser, or prompt changes | Namespace compatible artifacts and stage a complete replacement index where required. Roll back by publishing a previously approved snapshot under a fresh generation. | Try to mix embeddings from different models or dimensions, then demonstrate rollback. |
| A provider, OCR tool, or worker fails mid-job | Retry classified transient failures with bounded backoff and resume idempotent stages. Mark permanent or recurring failures for operator action. | Inject a timeout, throttling, missing executable, and restart. |
| A rule and source disagree, or a source contains instructions for the model | Escalate material disagreement. Treat retrieved text as evidence and keep tool scope and action permissions in server code. | Use a conflicting policy fixture and a retrieved passage containing an instruction. |
| A simulated return succeeds before the worker records completion | Reconcile using the same persisted idempotency key and return the actual recorded outcome. | Crash after the simulator writes the return and verify the retry leaves one record. |
| A deletion request affects historical evidence | Make affected records immediately inaccessible. Purge source artifacts, indexes, dependent caches, and eligible checkpoints under the retention policy, preserving only permitted audit metadata. | Inspect caches, case history, and trace exports after a deletion. |

Use durable SQLite job states, bounded retries and deadlines, stage checkpoints, stable idempotency keys, and a visible terminal failure reason. Recover only when exclusive local worker ownership has been established. Keep the reasons for retry and escalation inspectable. Automatic recovery covers known transient failures and repeatable stages. Ambiguous extraction, revoked sources, policy conflicts, and actions with uncertain authority require a safe stop or human decision.

### Monitoring and interview acceptance

- **Logs and traces.** Attach a correlation ID and capture spans for API, authorization, queue, graph route, tool, retrieval, model, review, ingest, publish, and refresh. Record durations, typed outcomes, source revision, generation, cache-hit reason, prompt/configuration version, and usage when available. Use structured redacted logs and a local trace export first. OpenTelemetry export can be optional. Keep case and run identifiers in permitted logs or traces, and use bounded labels in aggregate metrics.
- **Monitoring.** Track request and queue latency, stage failures, backlog age, source verification age, OCR quarantine rate, cache hit rate, stale-publication rejections, refresh queue depth, and publish-to-fresh-answer time. Display current source version, changes, failure reason, and job status to scoped staff. Make readiness and a stalled or failing pipeline visible. Keep audit records for publication, authorization-sensitive changes, approvals, and actions.
- **Evaluation.** Build fixtures for routing paraphrases, scanned pages, table citations, insufficient evidence, tenant isolation, and version changes. Measure routing, retrieval recall and ranking, answer support, escalation, reliability, and warm/cold cache latency. Separate deterministic offline tests, live model tests, and load measurements. Compare retrieval modes before promoting hybrid search. Report measured values with corpus size, versions, and the test environment. [OpenTelemetry Python](https://opentelemetry.io/docs/languages/python/)
- **Interview demonstration.** Upload a scanned shipping policy or table fixture, trace extraction and publication, answer an FAQ with a citation, and repeat to show a cache hit. Publish an updated policy, show invalidation and a fresh cited answer, then inject a transient failure and show the bounded retry in the trace. Show one deliberate quarantine and one cross-tenant denial. Rehearse the return approval/restart case separately.

### Delivery order and verification

- **Phase 2.** Context contracts, same-case clarification, route schema, and basic request correlation. Evaluate ambiguous semantic routing when the policy route has working evidence.
- **Phase 3.** Local job worker, restart recovery, retry limits, job visibility, and queue metrics.
- **Phase 4.** Version-bound return approval, execution checks, durable simulator idempotency, and action audit.
- **Phase 5.** Versioned text ingestion and lexical retrieval. Establish atomic catalog publication, cache invalidation, and the reviewed public FAQ cache with concurrency and isolation tests.
- **Phase 6.** Complete born-digital document formats and tables, then add the scanned/image OCR path and its quality gate, then evaluate live dense and hybrid retrieval. Verify each slice independently with cited fixtures and fault cases.
- **Phase 7.** Consolidate protected monitoring and trace views, SSE, broader evaluation, and the recorded interview walkthrough. Start collecting useful measurements as each phase lands.

**Verified in this design pass.** The existing Windows Python 3.12 suite passed 41 tests. A disposable two-connection SQLite 3.53.1 probe confirmed FTS5, WAL snapshot behavior, atomic publication and refresh-job persistence, and generation-protected writes. A single generation change made 4,000 old entries unreachable in fresh reads for one tenant and left the other tenant's hit intact. The probe also reproduced a pinned reader seeing its old snapshot, which is why the release check needs a fresh read. These are checks of the current app and the proposed database mechanism. End-to-end OCR, live Gemini behavior, caching integration, and production load remain implementation tests. Tesseract was absent from this session's PATH.

## Phase handoff

After each approved phase, run the relevant tests and report what changed, why it changed, how the architecture works, which functions to read, how to run and demonstrate the slice, what can be explained accurately in an interview, and what remains limited or unverified. Start the next phase only after the user requests it. Add files and behavior when the approved phase uses them.
