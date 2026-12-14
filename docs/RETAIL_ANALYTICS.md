# Retail return-rate analysis

The analytics workflow answers a bounded operations question using aggregate warehouse data and versioned policy excerpts. Staff submit it through the browser or CLI. FastAPI authorizes the session and supplies the tenant. LangGraph resolves the reporting period, gathers SQL and policy evidence in one read-only database snapshot, and renders a structured report.

| Evidence | How it is produced |
| --- | --- |
| `[M1]` | An allowlisted, parameterized SQL query groups delivered orders by category and delivery month. The numerator counts orders returned within 30 days, including day 30. The denominator includes all delivered orders in that cohort. The report compares the previous calendar month when a complete cohort is available. It ranks up to ten categories by the unrounded rate and shows change in percentage points. |
| `[P1]` and `[P2]` | pgvector ranks candidate policy revisions by cosine distance after scoping to the tenant, embedding profile, and effective date. The report includes the actual excerpt, source ID, revision, and effective dates for each match. An expired or future revision is excluded at the relevant month-end. |

`retail.coverage` records the observed date span in the demonstration warehouse. A report needs the whole delivery month and its full 30-day follow-up. When the previous month is unavailable, comparisons are null. The report checks policy evidence at the two period endpoints independently of metric coverage for the previous month. A pair of matching source IDs supports a comparison of revisions. The two month-end snapshots establish timing. A causal estimate or full revision history would require a separate analysis.

The application uses a dedicated PostgreSQL role with SELECT grants and row-level security. Each read-only transaction sets the tenant from the session and the queries include a tenant predicate. The operator connection indexes published fixture revisions separately. The embedding profile records provider, model, dimensions, and preprocessing, and a content fingerprint excludes stale vectors after a text edit. The small corpus uses exact pgvector search. The offline concept vectors validate retrieval mechanics with known labels. Gemini can be evaluated using a separately indexed profile. [pgvector cosine distance and exact search](https://github.com/pgvector/pgvector/tree/v0.8.1#querying)

The [demo setup](../README.md#run-the-retail-analytics-demo) uses a local Docker Compose service with fictional data. The app still runs its case workflows when the analytics DSN is absent. To use an existing PostgreSQL instance for a disposable demo, initialize an empty database as an operator with [schema](../warehouse/01-schema.sql) followed by [fixtures](../warehouse/02-fixtures.sql), then point the two DSNs at that database. The stack is a single-host demonstration. The analytics request runs synchronously and the durable queue handles case workflows.

## Evaluate against the labeled fixture

```powershell
.\.venv\Scripts\python.exe -m support.analytics_eval
.\.venv\Scripts\python.exe -m pytest -q tests/test_analytics_warehouse.py
```

The 13 scenarios cover tenant-specific policies, tied rankings, relative dates, a revision taking effect on the final day of the month, shipping and vendor policy distractors, a missing prior policy, and abstention when only expired or future policies exist. They also cover empty and incomplete cohorts, out-of-coverage months, invalid or ambiguous periods, and unsupported metrics. Exact SQL labels include ranks, the numerator and denominator, previous counts, and rate deltas. CI runs the evaluation with fixture vectors and exercises session-based tenant selection, row-level security, and database write denial.

### Run with live Gemini

On a fresh Compose warehouse, the evaluation fixtures load at first startup. If you already have a warehouse volume from the earlier demo, apply the new fixture once and rebuild the desired embedding profile. The SQL can be reapplied safely.

```powershell
docker compose -f compose.analytics.yml up -d --wait
docker compose -f compose.analytics.yml exec -T warehouse psql -v ON_ERROR_STOP=1 -U retail_owner -d retail_intelligence -f /docker-entrypoint-initdb.d/03-evaluation.sql
```

Set `GEMINI_API_KEY` locally, `RETAIL_WAREHOUSE_DSN` to the demo reader, and `RETAIL_WAREHOUSE_ADMIN_DSN` to the demo operator if indexing. The example uses the standard paid text rate for `gemini-embedding-001`. Set the rate for the model and tier you actually use, including `0` for a zero-cost tier. [Gemini API pricing](https://aistudio.google.com/docs/pricing#gemini-embedding)

```powershell
$env:GEMINI_EMBEDDING_MODEL = 'gemini-embedding-001'
$env:SUPPORT_EMBED_INPUT_USD_PER_MILLION = '0.15'
.\.venv\Scripts\python.exe -m support.analytics_eval --provider gemini --index --repeats 3
```

`--index` embeds the demo policy corpus and reports its setup cost separately. Omit it when a compatible index is already present. `--case` selects a small sample for a smoke test. The evaluator calls Gemini for embeddings and uses the app’s existing fixed SQL and report renderer. It runs sequentially, emits per-case results, and exits nonzero for unexpected outcomes or label failures. Each full repeat sends seven query embedding calls. Extra token count requests may follow when the embedding response omits usage.

| Metric | Definition |
| --- | --- |
| Citation precision and recall | Exact matches divided by the number returned and the number expected, respectively. A match includes the source, revision, requested as-of date, effective dates, and excerpt. |
| Exact citation-case accuracy | Fraction of report cases with the full expected citation list. This includes expected abstentions and excludes invalid-question labels. |
| p95 latency | Nearest-rank p95 for all attempts and, separately, completed policy lookups. Both include the graph and warehouse and exclude time spent on the evaluation-only token count fallback. Provider latency and raw per-case wall time are also reported. |
| Estimated cost | Provider-reported input tokens, or a fallback count of the exact embedding input, multiplied by the configured rate. The report separates query and optional indexing costs. When a call is unpriced, it shows the known subtotal and leaves the complete total null. Estimates can differ from billed usage. |

The live endpoint’s answers use one canonical policy search query for this metric. The paraphrased questions in the evaluation exercise the report planner. They share the same revision retrieval query.
