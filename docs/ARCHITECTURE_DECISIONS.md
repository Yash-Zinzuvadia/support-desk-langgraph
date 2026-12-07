# Architecture decisions

| Decision | Why it fits this project | Tradeoff |
| --- | --- | --- |
| Use SQLite on one host for business records and a separate maintained LangGraph checkpointer | Easy to run locally while demonstrating transactional boundaries and graph recovery | Cross-file commits require reconciliation. One worker owns a local database. |
| Put ownership, policy and action gates in application code | A model cannot grant access or authorize a simulated return through text | Rules and authorized tools need explicit schemas and tests as routes expand. |
| Use a durable queue and event rows | Jobs survive disconnects. Reconnecting clients can read committed progress | The stream observes progress through short SQLite reads. Event retention needs an owner when deploying beyond a demo. |
| Stage extraction and publish versions | A failed parser or OCR update leaves approved evidence usable while applicable | Operators inspect flagged imports and must withdraw known-invalid sources promptly. |
| Keep the initial shared cache narrow and key it to a tenant generation | Exact curated FAQs are easy to audit. A new source can invalidate prior answers without scanning cache rows | A generation change also expires answers unaffected by the specific document update. |
| Start with lexical retrieval and make exact vector search optional | FTS5 works offline. A bounded vector scan shows the dense and hybrid contracts without another service | Local scan size is capped. Live timings and model relevance depend on the actual provider and corpus. |
| Separate offline verification from live model evaluation | CI covers workflow rules, data boundaries, and replay with no paid calls | Provider response quality and billing need their own credentialed, labeled evaluation. |
| Report provider token counts and configured cost estimates | Staff can inspect actual reported usage alongside conservative context budgets | An estimate covers only metered calls and supplied prices. Provider invoices are authoritative for billing. |
