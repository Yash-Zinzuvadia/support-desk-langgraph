# Interview walkthrough

## 30-second introduction

“I built an authenticated support desk for order tracking, policy questions and simulated returns. It ingests tables and scanned documents, cites the exact policy revision and handles updates to cached answers. LangGraph coordinates scoped tools, review, and supervisor approval. SQLite keeps jobs, approval records, and progress durable so I can restart the worker and demonstrate recovery.”

## Two-minute architecture explanation

“FastAPI resolves the session and persists an authorized job. A single local worker runs LangGraph, with checkpoints in a separate SQLite file. Each model role gets a small, versioned input. A tracking question reads order data directly. A policy question can retrieve scoped current passages. For a return, Python checks eligibility and an authenticated supervisor approves the saved proposal. The simulator uses an idempotency key and an order uniqueness rule so a successful action can survive a lost response without repeating it.

“The ingestion pipeline stages a source revision and publishes it after any required review. It can extract tables or OCR page regions while keeping where the evidence came from. FTS5 works offline. Optional Gemini embeddings support dense ranking and hybrid fusion. A tenant generation forms part of the reviewed FAQ cache key, and final release rechecks applicability. If publication races with a draft, the workflow tries once with fresh evidence.

“The browser and CLI can reconnect to durable run events. Staff traces show the request ID, run transitions, token budget estimates, and any provider-reported usage. The main test suite runs offline. The live evaluation is a separate run with explicit credentials.”

## Five-minute demo

Prepare a seeded pair of disposable databases and a running server. Pre-stage the mixed PDF from [Phase 6](PHASE_6.md) and a replacement for the shipping FAQ from [Phase 5](PHASE_5.md). Start with a fresh eligible order so prior simulated actions do not affect the demonstration.

1. **Minute 1. Show scoped tracking and live progress.** Submit `Track ORD-1002` as Alice. Show browser progress or `cli.py events RUN_ID`. Load the same case as Bob and get a 404. Use the supervisor trace to show that tracking used the direct order route.
2. **Minute 2. Show a scanned citation.** Inspect the staged mixed PDF, publish it, and ask `Scanned shipping estimates?`. Point out the Page 2 OCR citation and the native paragraph on Page 1.
3. **Minute 3. Change a source.** Ask the exact shipping FAQ twice and show the cache hit in staff case diagnostics. Publish the staged replacement and ask once more. Compare answer text, revision, generation, and the next cache hit.
4. **Minute 4. Restart during approval.** Request `Return ORD-1001` on fresh seed data. Stop and restart the server with the same two SQLite files. Open the saved case as supervisor and inspect the exact proposal. Approve it once and show the receipt and audit events.
5. **Minute 5. Discuss replay and evaluation.** Show the lost-response regression and the bounded retry using the Phase 4 demo or its focused test. Open the offline lexical/dense/hybrid comparison. Explain that the fixture measures expected ranking behavior with constructed vectors and that provider quality needs live evaluation.

## Concept, code, and evidence

| Interview concept | Code to show | Verification to show |
| --- | --- | --- |
| Authenticated scope and allowed tools | [storage.py](../support/storage.py), [tools.py](../support/tools.py) | [test_api.py](../tests/test_api.py), [test_knowledge.py](../tests/test_knowledge.py) |
| Budgeted context and complete tool exchanges | [context.py](../support/context.py), [evidence.py](../support/evidence.py) | [test_context.py](../tests/test_context.py), [redacted role inputs](PHASE_5.md#inspect-the-inputs-the-models-receive) |
| Publication, answer freshness, and late drafts | [ingestion.py](../support/ingestion.py), [knowledge.py](../support/knowledge.py) | [test_knowledge.py](../tests/test_knowledge.py) |
| OCR and hybrid retrieval | [document_extract.py](../support/document_extract.py), [retrieval_rank.py](../support/retrieval_rank.py) | [test_ingestion_formats.py](../tests/test_ingestion_formats.py), [test_hybrid.py](../tests/test_hybrid.py) |
| Restart and duplicate action prevention | [worker.py](../support/worker.py), [returns.py](../support/returns.py) | [test_returns.py](../tests/test_returns.py) |
| Progress, diagnostics, and usage | [run_stream.py](../support/run_stream.py), [run_trace.py](../support/run_trace.py), [provider_usage.py](../support/provider_usage.py) | [test_operations.py](../tests/test_operations.py) |

The demo shows one local worker, a simulated commerce adapter, curated FAQ caching, and a small labeled evaluation. Report the measured fixture results and the exact model configuration when you have run a live comparison. [Phase 7 measurements and limits](PHASE_7.md)
