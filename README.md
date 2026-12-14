# Retail Operations Intelligence

A retail operations application with staff analytics, order tracking, return approvals, and policy Q&A. The analytics workflow uses PostgreSQL for delivery-cohort metrics and pgvector for historical policy evidence. The case workflow uses FastAPI, LangGraph checkpoints, and SQLite. Both workflows operate on fictional data and offer a local mode. Gemini is optional.

## Demo and live benchmark

**Try it in the staff workspace:** “Which categories had the highest return rates in 2025-05, and did the return policy change?”

The North demo ranks **Peripherals** first at **75%** (3 of 4 deliveries), up from **25%** in April. The report cites the April and May month-end revisions of the return policy, showing a change from **14 to 30 days** on May 15. The report shows when the policy changed and leaves causation open.

| Live evaluation metric | Result |
| --- | ---: |
| Scenario runs passed | 39/39 across 13 labeled scenarios and three repetitions |
| Exact citations matched | 33/33, with 100% precision and recall |
| Completed policy lookup latency | 619 ms p95 across 21 lookups |
| Gemini embedding latency | 566 ms p95 across 21 calls |
| Estimated Gemini Free Tier cost | $0.00 for 273 query tokens and $0.00 for 280 indexing tokens |

The benchmark used live `gemini-embedding-001` embeddings and a local embedded PostgreSQL instance with pgvector and fictional data. Workflow latency includes SQL and retrieval and excludes evaluation-only token counting. [Benchmark reproduction and metric definitions](docs/RETAIL_ANALYTICS.md#run-with-live-gemini)

## Run the retail analytics demo

Start with the [Windows setup](#start-on-windows-powershell) to install dependencies and seed the local accounts. Start the warehouse in a second PowerShell window from this checkout. The Compose file requires Docker and binds the warehouse to loopback port `55432`.

```powershell
docker compose -f compose.analytics.yml up -d --wait
$env:RETAIL_WAREHOUSE_ADMIN_DSN = 'postgresql://retail_owner:local-owner-demo@127.0.0.1:55432/retail_intelligence'
.\.venv\Scripts\python.exe cli.py analytics-index
Remove-Item Env:RETAIL_WAREHOUSE_ADMIN_DSN
$env:RETAIL_WAREHOUSE_DSN = 'postgresql://retail_reader:local-reader-demo@127.0.0.1:55432/retail_intelligence'
.\.venv\Scripts\python.exe -m support.analytics_eval
.\.venv\Scripts\python.exe app.py
```

If the app is running in another window, stop it and start it in the window with `RETAIL_WAREHOUSE_DSN` set. Open [Retail Operations Intelligence](http://127.0.0.1:8000), sign in as `agent`, and submit the prefilled question in **Return-rate analysis**. In the North fixture, Peripherals rises from 25% in April to 75% in May, and the cited policy changes from a 14-day to a 30-day window on May 15. Sign in as `south-supervisor` to compare a different tenant with a different policy history.

```powershell
.\.venv\Scripts\python.exe cli.py --user agent analytics "Which categories had the highest return rates in 2025-05, and did the return policy change?"
```

The report supports category return rates for one month specified as `YYYY-MM` or `last month` in UTC. North and South have fully observed April and May 2025 cohorts. The warehouse counts returns within 30 days of delivery and ranks the selected month’s categories by that rate. The policy review retrieves the relevant revision at each month-end, with excerpts and effective dates. The two sources establish timing. Measuring a causal effect would require a separate study.

The evaluation covers 13 labeled scenarios and scores the ranked SQL result, tenant and period, cited policy revision and excerpt, policy comparison, and failure behavior. It reports citation precision, recall, exact citation-case accuracy, and p95 latency. The default fixture uses deterministic vectors and pgvector cosine distance. Live Gemini mode also reports provider latency and estimated token cost. [Analytics evaluation setup and metric definitions](docs/RETAIL_ANALYTICS.md#evaluate-against-the-labeled-fixture)

This checkout implements all seven phases of the [implementation plan](plan.md). It supports authenticated tracking, same-case clarification, bounded model inputs, durable runs, supervisor-approved simulated returns, and cited policy answers with generation-aware caching. The policy catalog supports document extraction, OCR, and optional hybrid retrieval. The browser and CLI can watch committed run progress live.

| Phase | Explainer |
| --- | --- |
| 1 | [Authenticated SQLite core](docs/PHASE_1.md) |
| 2 | [Model context and same-case clarification](docs/PHASE_2.md) |
| 3 | [Durable SQLite jobs and restart recovery](docs/PHASE_3.md) |
| 4 | [Proposal-bound simulated returns](docs/PHASE_4.md) |
| 5 | [Versioned policy retrieval and reviewed answer caching](docs/PHASE_5.md) |
| 6 | [Document ingestion, OCR, and hybrid retrieval](docs/PHASE_6.md) |
| 7 | [Live monitoring, evaluation, and interview demo](docs/PHASE_7.md) |

[High-level design](docs/HLD.md) · [Low-level design](docs/LLD.md) · [Architecture decisions](docs/ARCHITECTURE_DECISIONS.md) · [Interview walkthrough](docs/INTERVIEW_WALKTHROUGH.md)

## Start on Windows PowerShell

Run these commands in the folder containing `app.py`. Python 3.12 is the verified runtime.

```powershell
uv venv --python 3.12
uv pip sync requirements-lock.txt
.\.venv\Scripts\python.exe cli.py seed
.\.venv\Scripts\python.exe app.py
```

If you use the Windows Python launcher instead of uv, replace the first two commands with these.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
```

The seed command asks for a local demo password of 12–128 characters and stores salted Argon2id hashes for the fictional accounts. Use a password dedicated to this demo. Re-running the seed adds missing fictional policy sources and preserves existing credentials, orders, delivery dates, and document revisions. Run it once after upgrading an existing demo database to Phase 5. Stop the server with Ctrl+C. Use `app.py --port 8001` if the default port is busy.

Open [Retail Operations Intelligence](http://127.0.0.1:8000). The API schema is at [FastAPI docs](http://127.0.0.1:8000/docs).

| Tenant | Customer accounts | Staff accounts |
| --- | --- | --- |
| north | `alice`, `bob` | `agent` can inspect and `supervisor` can decide |
| south | `carol` | `south-supervisor` can decide |

Staff can inspect cases in their own tenant. A customer can open cases and load only their own. Order tools always use the case customer's scope. Staff sign in to load a known case ID.

## Demonstrate the workflow

1. Sign in as `alice` and run `Where is ORD-1002?` in offline mode. The answer reports that the keyboard shipped.
2. Run `I want a refund`. The case asks for an order ID. Enter `ORD-1001` in **Reply to this case**. The same case pauses for supervisor approval on fresh seed data. Copy the case ID before sign-out or reload.
3. Sign out and sign in as `bob`. Paste the same ID and load it. The server responds with “Case not found.”
4. Sign in as `agent` and load the ID. Expand **Tool evidence** and **Model context budgets**. Sign in as `supervisor` to see the decision form.
5. Optionally restart the server before loading the case as supervisor. The same ID brings back the pending proposal. Review its order, policy version, expiry, and fingerprint. Approve once and reload the case as `alice` to see the simulated return ID. Staff can expand **Return audit events**.

For more offline examples, try `Return ORD-1003` for an ineligible order, `I want a refund` for an order-ID clarification, and `Track ORD-9999` as Alice for an unavailable order. Bob owns ORD-9999. Alice and Carol each have their own ORD-1001 with different products. The seeded delivery dates are relative to setup day, so the eligible fixture ages out of its 30-day window over time.

### Use the CLI

Run or inspect cases from a second terminal while the web server is running. The CLI signs in to the same API and prompts for the chosen account's password.

```powershell
.\.venv\Scripts\python.exe cli.py run "Track ORD-1002"
.\.venv\Scripts\python.exe cli.py run "I want a refund"
.\.venv\Scripts\python.exe cli.py follow-up CASE_ID QUESTION_ID ORD-1001
.\.venv\Scripts\python.exe cli.py --user supervisor show CASE_ID
.\.venv\Scripts\python.exe cli.py --user supervisor resume CASE_ID approve --proposal-id PROPOSAL_ID --proposal-digest PROPOSAL_DIGEST --note "Checked the evidence"
.\.venv\Scripts\python.exe cli.py graph
```

Replace `CASE_ID` with the returned `thread_id` and `QUESTION_ID` with `clarification.clarification_id`. The CLI prints an `X-Request-ID` value to stderr so you can look it up in the server's JSON request events. Pass `--port 8001` before the subcommand if using a nondefault port. Graph export and seeding are local commands that work with the server stopped.

For approval, copy `pause.proposal_id` and `pause.proposal_digest` from the supervisor's `show` result. The proposal expires after 15 minutes. A material order or policy change requires a new case and fresh approval. Each tenant can create one full-order simulated return per order. The [Phase 4 explainer](docs/PHASE_4.md) shows how to use fresh SQLite files for repeated demonstrations and how to simulate a lost response after the return commits.

By default, the CLI polls submitted work and prints the final case view. To see the durable run independently, use the returned run ID in the following commands.

```powershell
.\.venv\Scripts\python.exe cli.py --no-wait run "Track ORD-1002"
.\.venv\Scripts\python.exe cli.py events RUN_ID
.\.venv\Scripts\python.exe cli.py --user supervisor trace RUN_ID
.\.venv\Scripts\python.exe cli.py watch RUN_ID
.\.venv\Scripts\python.exe cli.py run-status RUN_ID
.\.venv\Scripts\python.exe cli.py --user agent queue
```

Use `cli.py cancel RUN_ID` as the case owner or a same-tenant supervisor. The browser streams committed progress and falls back to status polling when needed. The server terminal shows JSON queue and provider events linked to the originating request ID and run ID. Staff queue counts and redacted trace exports are available through the CLI and API. [Phase 7 monitoring and readiness](docs/PHASE_7.md)

### Demonstrate policy retrieval and cache invalidation

Run `How long does standard shipping take?` twice as Alice on fresh seed data. Both answers cite the North policy at five business days. Use `cli.py --user supervisor show SECOND_CASE_ID` to inspect `knowledge.cache`, `knowledge.generation`, and `model_turns`. A hit uses the saved reviewed answer and has zero specialist turns. Carol's South policy says seven business days.

Use `kb-stage`, `kb-publish`, `kb-status`, and `kb-withdraw` to demonstrate a source change. Publishing a replacement under the same source ID advances the tenant generation. The next eligible FAQ request regenerates from the new document. The [Phase 5 demo](docs/PHASE_5.md#run-the-source-change-demo) shows the commands and expected outputs.

### Ingest a document and inspect its citations

The local operator can stage TXT, Markdown, PDF, DOCX, HTML, PNG, JPEG, CSV, and XLSX. Tables preserve header and row labels. Scanned pages and images use local Tesseract OCR when it is installed. Use `kb-inspect TENANT SOURCE VERSION` before publishing to review extracted passages, quality warnings, and source locations. Use `kb-stage-url` for explicitly allowlisted HTTPS pages. [Phase 6 scanner and table demo](docs/PHASE_6.md#run-the-demo-on-windows)

Configure `GEMINI_API_KEY` and run `kb-embed TENANT SOURCE VERSION` to build compatible vectors for approved public passages. Set `SUPPORT_KB_RETRIEVAL=hybrid` for live standalone policy retrieval in Gemini mode. Use `python -m support.retrieval_eval --provider offline` from the project environment to compare lexical, dense, and hybrid ranking on the labeled fixture. The offline fixture uses constructed vectors. [Retrieval comparison and limits](docs/PHASE_6.md#verification-and-interview-notes)

### Enable Gemini

Copy `.env.example` to `.env` next to `app.py`. Set `GEMINI_API_KEY` and `GEMINI_MODEL` locally. Choose a model available to your API project that supports function calling and structured JSON output. Restart the server and select Gemini, or add `--mode gemini` to a CLI run. The app keeps provider credentials in the server process and reports a workflow escalation on model failure. [Gemini model documentation](https://ai.google.dev/gemini-api/docs/models) · [LangChain Gemini adapter](https://docs.langchain.com/oss/python/integrations/chat/google_generative_ai)

## HTTP interface

| Method and path | Input | Access |
| --- | --- | --- |
| GET `/`, `/health`, `/ready` | None | Public loopback UI, worker availability, and local readiness |
| POST `/api/login` | `{"username":"alice","password":"…"}` | Sets an HttpOnly, SameSite=Strict session cookie |
| GET `/api/me` | Session cookie | Current account, role, and tenant |
| POST `/api/logout` | Session cookie | Revokes the session and clears the cookie |
| POST `/api/run` | `{"message":"Track ORD-1002","mode":"demo"}` | Customer |
| POST `/api/analytics/returns` | `{"question":"Category return rates in 2025-05?","provider":"fixture"}` | Staff in their authenticated tenant |
| GET `/api/thread?id=UUID` | Case ID and session cookie | Owner or same-tenant staff |
| POST `/api/follow-up` | `{"thread_id":"UUID","clarification_id":"UUID","message":"ORD-1001"}` | Owning customer with the current clarification ID |
| POST `/api/resume` | Case ID and `decision` with `approved`, `proposal_id`, `proposal_digest`, and optional `note` | Same-tenant supervisor |
| GET `/api/runs/{run_id}` | Run ID and session cookie | Owner or same-tenant staff |
| GET `/api/runs/{run_id}/events` | Run ID, session cookie, optional `Last-Event-ID` | Owner or same-tenant staff |
| GET `/api/runs/{run_id}/trace` | Run ID and session cookie | Same-tenant staff |
| POST `/api/runs/{run_id}/cancel` | Run ID and session cookie | Owner or same-tenant supervisor |
| GET `/api/queue` | Session cookie | Staff, for their tenant |

Submissions to `/api/run`, `/api/follow-up`, and `/api/resume` return HTTP 202 with a persisted run ID. Poll run status, then load the case to see its answer or pending question. A case with an active run rejects another continuation with HTTP 409.

Missing sessions get 401. A valid account with the wrong role gets 403 on a case it can read. Missing and inaccessible cases get the same 404. A duplicate or otherwise inapplicable resume gets 409. Schema errors get 422 with a generic message. Rate and queue limits return 429 with `Retry-After`. JSON endpoints require the correct content type and have a 16,000-byte body limit. Approval accepts a real Boolean. The server attaches the supervisor ID from the session.

## Read the implementation in this order

| File | Why read it |
| --- | --- |
| [app.py](app.py) and [support/auth.py](support/auth.py) | Follow login, cookie issuance, session lookup, and HTTP validation |
| [support/storage.py](support/storage.py) | Read the schema, tenant/customer relationships, and scoped SQL |
| [support/service.py](support/service.py) | See the ownership check before checkpoint lookup and the role-specific response |
| [support/graph.py](support/graph.py) and [support/schemas.py](support/schemas.py) | Trace state, reducers, model and tool routing, and interrupt/resume |
| [support/context.py](support/context.py) and [support/evidence.py](support/evidence.py) | See role budgets, evidence selection and freshness checks, and provenance |
| [support/jobs.py](support/jobs.py) and [support/worker.py](support/worker.py) | Follow the durable claim, retry, cancellation, and recovery paths |
| [support/returns.py](support/returns.py) | Follow proposal binding, approval, simulator execution, and receipt reconciliation |
| [support/tools.py](support/tools.py) and [support/models.py](support/models.py) | Compare the model-facing schemas, injected runtime scope, and actual tool calls |
| [support/ingestion.py](support/ingestion.py) and [support/knowledge.py](support/knowledge.py) | Trace staged publication, scoped FTS5 retrieval, citation rechecks, and FAQ cache release |
| [support/document_extract.py](support/document_extract.py), [support/ocr.py](support/ocr.py), and [support/embeddings.py](support/embeddings.py) | Follow rich document extraction, OCR confidence, and vector reuse |
| [support/run_stream.py](support/run_stream.py), [support/run_trace.py](support/run_trace.py), and [support/provider_usage.py](support/provider_usage.py) | Inspect SSE replay, staff trace redaction, and separate token usage and estimated cost |
| [tests/test_api.py](tests/test_api.py) and [tests/test_workflow.py](tests/test_workflow.py) | See executable authorization, workflow, and restart cases |
| [tests/test_context.py](tests/test_context.py) and [tests/test_follow_up.py](tests/test_follow_up.py) | See context limits, isolation, replay protection, and request correlation |

Continue with the [code walkthrough](docs/CODE_WALKTHROUGH.md), [LangGraph guide](docs/LEARN_LANGGRAPH.md), and [interview notes](docs/INTERVIEW_PREP.md).

## Storage and operating limits

- `data/support.sqlite` holds users, orders, cases, durable runs, proposals, decisions, simulated returns, action audit events, document revisions, scoped search indexes, and reviewed policy answers. SQLite foreign keys are enabled per connection. WAL and a five-second busy timeout support short transactions on one local host.
- `data/checkpoints.sqlite` holds LangGraph messages, evidence, pending interrupts, and decisions. A case row commits before graph execution starts. These writes use separate files and a process stop between them can leave a case without usable workflow state.
- If you have checkpoints from the unauthenticated demo, keep your original database as an archive. The upgraded API resolves a new authenticated case row before opening a checkpoint. Historical UUIDs without those rows cannot be loaded or resumed. Start new cases with the seeded accounts.
- One local worker owns the database through an OS file lock. The worker gets three attempts and a default 120-second wall-clock deadline per run. Set `SUPPORT_RUN_DEADLINE_SECONDS` locally to adjust the deadline. Cancellation is checked at safe boundaries, and a live provider call can finish before stopping.
- Approved proposals can create a durable simulated return. The simulator uses a separate transaction, and restart recovery can reconcile its saved receipt after an interrupted run.
- Policy retrieval defaults to lexical search. Dense and hybrid mode use a bounded vector scan. Shared answer caching covers three curated, exact FAQs with lazy refresh.
- A paused case can be resumed when its stored workflow and prompt versions match the currently deployed contracts. Incompatible pauses require a new case. Authorized users can still inspect completed cases from the earlier version.
- Run on loopback with fictional data. The local HTTP configuration uses a session cookie without the Secure flag and enables local login and queue limits. Wider deployment requires TLS, deployment access controls, and a retention policy. [Backup, recovery, and optional Docker](docs/PHASE_7.md#operate-and-recover-the-demo)

## Run tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -B -m support.workflow_eval
.\.venv\Scripts\python.exe -B -m support.retrieval_eval --provider offline
```

Tests use temporary application and checkpoint databases, a real FastAPI app and LangGraph runtime, and offline or stubbed model responses. They cover access, context limits, queue recovery, simulator crash recovery, retrieval scope, prompt injection, citation freshness, document parsing, and compatible vector reuse. Install Tesseract and its English language data to run the end-to-end OCR fixtures.

The default checks make zero model-provider calls. For an explicitly live spot check, configure `GEMINI_API_KEY` and `GEMINI_MODEL` and run `support.workflow_eval --mode gemini --case tracking` as a Python module. [Model selection and measurements](docs/PHASE_7.md#observe-provider-usage-and-cost)
