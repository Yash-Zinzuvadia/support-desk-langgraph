# Phase 7. Live monitoring, evaluation, and interview demo

The application now streams committed run progress, can export a staff-only trace, and reports local readiness. The offline suite and labeled evaluations run without model credentials. This phase also provides a clean Windows setup path, a GitHub Actions workflow, optional Docker packaging, and a repeatable interview demo.

## See live progress

Start the app using the [README](../README.md). Use separate PowerShell terminals for the server and CLI. Leave the first terminal open for structured request and worker messages.

```powershell
.\.venv\Scripts\python.exe app.py
```

```powershell
.\.venv\Scripts\python.exe cli.py --no-wait run "How long does standard shipping take?"
.\.venv\Scripts\python.exe cli.py events RUN_ID
.\.venv\Scripts\python.exe cli.py events RUN_ID --after 2
.\.venv\Scripts\python.exe cli.py --user supervisor trace RUN_ID
.\.venv\Scripts\python.exe cli.py --user agent queue
```

Use the returned `run_id` in the following commands. The server logs show a server-generated request ID, run ID, status, attempts, and queue wait. The `events` command prints events as JSON lines and can resume after a known event sequence. It shows a final authorized answer when available. The browser uses the event feed to display progress and then loads the normal case view for approval or clarification controls. `watch` and `run-status` remain available to poll a run.

| View | What you can see |
| --- | --- |
| Server terminal | Request and worker events, response status, latency, run IDs, provider timing, and numerical usage |
| CLI `events` | Committed transitions, safe reasons, attempts, and the authorized settled case |
| CLI `trace` | Same-tenant staff export with the originating request ID, event history, checkpoint steps, and provider totals |
| CLI `queue` | Same-tenant staff counts by state and oldest waiting time |
| `/health`, `/ready` | Worker availability and local readiness |

SSE uses IDs stored in SQLite. Queue state and its event snapshot commit together, so reconnecting clients can replay a retry or cancellation they missed. A final answer is read again through case authorization. An older run can replay its transitions, but the stream serves a case snapshot only for the latest settled run. Retrying a stream neither creates a run nor submits a model request. Session expiry or logout closes the active stream. [SSE format and reconnect protocol](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events/Using_server-sent_events)

## Observe provider usage and cost

The trace distinguishes three measurements.

| Measurement | Source |
| --- | --- |
| Role input budget and output reserve | The context builder. Offline counts are UTF-8 estimates. Gemini text counts still have estimated provider framing. |
| Input, output, cached input, and reasoning tokens | Gemini response metadata when available. Cached and reasoning counts are subsets. A count-only call is listed separately. |
| Estimated USD | Reported counts multiplied by the operator's configured rates. A missing count or rate leaves the applicable estimate unknown. |

Set the per-million-token rates in [.env.example](../.env.example) to match the model and billing tier used by the local server. The app counts successful metered chat calls, tracks embedding query calls separately, and leaves charges for unmetered or failed calls unknown. The export includes the number of calls with an estimate. Expected USD is an estimate based on reported usage and configured rates. Bulk local ingestion embeddings, invoice discounts, and storage charges are outside run estimates. [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing)

The default tests and evaluations use offline fixtures and cost zero provider tokens. Terra or Luna can be selected where the Codex client supports them to run commands and summarize failures. Model choice affects the coding assistant's work. Application tests that exercise Gemini use `GEMINI_MODEL` instead. A compatible lower-cost option to evaluate is `gemini-3.1-flash-lite`. Provider token counts, quality, and latency vary by model. Compare them using the same labeled cases and inspect the results by role. [Codex model choices](https://learn.chatgpt.com/docs/models) · [Gemini Flash-Lite capabilities](https://ai.google.dev/gemini-api/docs/models/gemini-3.1-flash-lite)

## Run the checks

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider
.\.venv\Scripts\python.exe -B -m support.workflow_eval
.\.venv\Scripts\python.exe -B -m support.retrieval_eval --provider offline
```

The workflow evaluation runs ten fictional cases against the real queue. It checks the route, exact set of tools, citation where applicable, the supported outcome, and review behavior. The retrieval evaluation compares FTS5, dense, and hybrid ranking with synthetic vectors. These exercises require no credentials. GitHub Actions is configured for Python 3.12 on Windows and Ubuntu and runs these same commands. Ubuntu installs the English OCR runtime. Windows can skip OCR fixtures if Tesseract is unavailable.

For an intentionally small live comparison, configure `GEMINI_API_KEY` locally and set the exact model you want to measure. This calls the configured provider on the chosen synthetic cases.

```powershell
$env:GEMINI_MODEL = 'gemini-3.1-flash-lite'
.\.venv\Scripts\python.exe -B -m support.workflow_eval --mode gemini --case tracking --case shipping_faq
```

Run the same cases with a second compatible model to compare outcomes. Add a more ambiguous request or select a wider subset if you need evidence of semantic routing and grounding differences. Live retrieval quality is measured separately with `support.retrieval_eval --provider gemini`.

### Verified results

- **Windows Python 3.12.16.** A fresh virtual environment synchronized 78 locked packages and ran the offline smoke evaluation.
- **Regression suite.** All 149 tests passed, including event replay, lost session access, trace redaction, concurrent admission, and readiness.
- **Workflow evaluation.** All ten labels passed all five checks with zero provider calls. In one local run with a 20 ms worker poll, case completion p50 was 164 ms and p95 was 203 ms.
- **Loopback demo.** Edge opened the event stream and displayed the reviewed tracking answer. The CLI replayed from event 2 and exported the redacted trace. Five concurrent authenticated clients processed one tracking case each through one worker. Their completion p50 was 390 ms, p95 was 612 ms, and median queue wait was 285 ms. These are local smoke measurements.
- **Live model evaluation.** The entry point reported that local Gemini credentials and a model ID are required. The Phase 6 retrieval comparison reports separately labeled offline measurements.

## Operate and recover the demo

| Situation | What to do |
| --- | --- |
| Clean install or upgrade | Stop the app, save both databases, sync the lock file, and restart. The application schema migrates through version 6. Run `cli.py seed` to add missing fixtures while preserving existing credentials, document revisions, and orders. |
| Need a backup | Stop the server and any local catalog command. Use SQLite's backup API to save both database files into a new directory. Record the app version and restore them as a pair into another directory. Application and checkpoint writes use separate commits. |
| Pending approval after restart | Keep the same database pair and resume as the same-tenant supervisor. A pause created under an incompatible workflow or prompt version requires a new case. |
| Job interrupted or simulator response lost | Restart the local worker with the same database pair. It reconciles the checkpoint and durable receipt, then retries within the saved attempt and deadline limits when appropriate. |
| 429 on login or submission | Honor `Retry-After`. Defaults are 20 login attempts per address per minute, 20 admitted runs per actor per minute, three active runs per actor, and 12 per tenant. Settings are in [.env.example](../.env.example). |
| Stale or revoked policy | Withdraw the known-invalid source promptly. Stage and publish a corrected version. Old FAQ cache rows become ineligible immediately at the generation boundary. |
| Need repeatable data or disposal | Use fresh `SUPPORT_DB` and `CHECKPOINT_DB` paths. Backups, databases, and traces may carry case or operational information and should stay under local access controls. |

Login rate windows expire on later checks. Session records expire and are cleaned when new sessions are created. Other case histories, source revisions, cached rows, run events, and audits remain in the current local files. The prototype has no scheduled retention job or multi-host queue. Keep the loopback binding for local work. A wider deployment requires HTTPS, deployment access controls, a retention policy, and production capacity testing.

### Optional Docker

The [Dockerfile](../Dockerfile) packages the app with English Tesseract. Use a named volume for both SQLite files and bind the published port to local loopback.

```powershell
docker build -t support-desk .
docker volume create support-desk-data
docker run --rm -it -v support-desk-data:/data support-desk python cli.py seed
docker run --rm -p 127.0.0.1:8000:8000 -v support-desk-data:/data support-desk
```

The image recipe is included. A container engine was unavailable on the verification host. The CI workflow is configured in the repository and was not executed on a hosted runner in this session.

## Read and explain

| Component | Where to start |
| --- | --- |
| Rate limits and durable run events | [limits.py](../support/limits.py), [jobs.py](../support/jobs.py), [ops_schema.py](../support/ops_schema.py) |
| SSE replay and redaction | [run_stream.py](../support/run_stream.py), [run_trace.py](../support/run_trace.py), [app.py](../app.py) |
| Provider usage and estimates | [provider_usage.py](../support/provider_usage.py), [models.py](../support/models.py) |
| Verification | [test_operations.py](../tests/test_operations.py), [workflow_eval.py](../support/workflow_eval.py), [CI workflow](../.github/workflows/ci.yml) |

In an interview, describe three records separately. The queue event shows what the worker committed. The checkpoint shows workflow progress and lets the graph resume. The action audit shows how a supervisor decision and simulated commerce outcome were recorded. The [interview walkthrough](INTERVIEW_WALKTHROUGH.md) includes a 30-second introduction, two-minute explanation, and five-minute demo. [High-level design](HLD.md) · [Low-level design](LLD.md)
