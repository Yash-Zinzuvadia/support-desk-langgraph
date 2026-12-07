# Phase 5. Versioned policy retrieval and reviewed answer caching

Customers can ask standalone questions about store policy and receive answers with a document version and passage citation. The same catalog provides evidence for returns. Tracking still reads the order record directly. An operator can stage and publish a replacement while the application is running. Publication immediately makes the previous generation's cached answers ineligible.

[Phase 6](PHASE_6.md) extends these contracts to richer document formats, OCR, and optional hybrid search.

## Follow one policy question

1. Alice asks `How long does standard shipping take?`. Triage recognizes the exact curated FAQ. Other policy questions go through the offline keyword classifier or the configured Gemini structured classifier.
2. The graph checks for a reviewed FAQ answer with the current tenant, question, generation, and configuration. It reopens the cited passage and checks audience, dates, and answer integrity. Alice's first request misses.
3. The specialist proposes `search_knowledge_base`. LangGraph's `ToolNode` injects the verified case scope. The query selects the current applicable revision, then ranks scoped FTS5 matches. Ranking counts matching text in each result, with extra weight for matches in the title. The FTS5 query contains quoted terms joined by AND. The caller supplies neither the tenant nor an effective date. [SQLite FTS5](https://sqlite.org/fts5.html)
4. The specialist proposes an exact quote and citation. Python verifies both against an answerable and complete passage from this case. The reviewer judges whether the quote answers the question. The offline reviewer uses a scripted verdict after deterministic checks. Missing, oversized, or ambiguous evidence sends the case to support with a safe message.
5. Before publishing, the graph opens a fresh SQLite transaction and validates the generation, time window, current customer access, and retrieved passages. It records the answer for the case and, for an eligible FAQ, writes the reusable answer in the same transaction. The next Alice case can reuse it with zero specialist or reviewer calls.
6. The case API checks the saved release again before returning text or citations to the browser or CLI. Staff diagnostics show the cache result, generation, retries, tool name, and passage count. Staff case views omit customer-specific policy text.

For an actual return, the specialist also looks up the order and executable rules and requests the Python eligibility decision. The published `returns` passage must match the executable policy version and terms. The proposal binds that passage into its fingerprint. The simulator rechecks the citation before it commits a new return. An already committed simulator receipt remains the record of what happened. See the [Phase 4 explainer](PHASE_4.md).

## Stage and publish

The local operator runs ingestion commands under filesystem access to the application database. Customer and staff HTTP sessions have no ingestion endpoint. The pipeline reads UTF-8 TXT and Markdown, calculates a SHA-256 hash of the file bytes, and creates passages with line or heading locations. Markdown is treated as text. A stage records its revision and state, parses outside the write lock, and then writes the passages and FTS5 entries. An excerpt cut out of an oversized paragraph can be indexed for discovery. An answer must use a complete paragraph from a revision explicitly staged with `--answerable`.

The source ID stays stable across revisions. Publishing only accepts the latest completed stage. One transaction publishes the revision, increments the tenant's catalog generation, appends publication history, and records pending refresh entries for the curated FAQ keys. A parsing failure leaves the last published version serving while it remains applicable. Withdraw a source immediately if it has become unreliable. Withdrawal also revokes staged revisions and advances the generation.

Effective dates follow UTC. For each source, retrieval uses the latest published revision whose start has arrived, subject to its end date and audience. An expired or narrower replacement never makes its predecessor eligible again. An older stage that finishes late cannot overwrite a newer desired revision. A stage interrupted mid-parse stays visible as `staging` and the operator can submit a new revision.

| Limit | Phase 5 setting |
| --- | --- |
| Document | 64 KiB and up to 100 passages |
| Passage | 620 UTF-8 bytes, with heading and line provenance |
| Search | 240 characters, up to 12 literal terms, one search per investigation, two returned passages |
| Context | 3 KiB per tool result, 12 KiB total evidence per role, plus existing token and output budgets |
| Cache | Three exact curated English questions, 15-minute maximum TTL, earlier expiry at the next tenant catalog boundary |

## Why yesterday's cached answer stops serving

Suppose North's shipping policy changes from five business days to three. Each cache entry carries its tenant, normalized exact question, catalog generation, retrieval and answer configuration, expiry, and cited chunk. After publication, a new search or cache lookup reads the incremented generation. Thousands of older entries can stay in SQLite while a single generation change makes them ineligible. South has its own generation and keeps its answer.

A new source can change the correct answer even if yesterday's answer had no reference to it. This is why the lookup checks the tenant generation and caps its TTL at the earliest scheduled catalog change. The source reference still matters. A hit rechecks that the specific chunk, version, content, effective date, and audience remain usable. Cases with an applicable customer-specific source bypass the shared cache. Answers about an order, approvals, and personal discussions are outside the curated keys.

If publication lands during review, the first draft fails the fresh release check. The graph clears the old active tool exchange and repeats evidence collection and review once. A second change results in escalation. Publication and cache writes use SQLite write transactions, with no model call inside the transaction. The freshness guarantee applies at transaction time and again at case read. A response already delivered cannot be recalled. [SQLite isolation](https://sqlite.org/isolation.html)

Refresh in this phase is lazy. The first eligible case after publication recomputes and reviews the answer, and its successful cache write marks that FAQ's refresh entry complete. The existing single worker serializes case runs. The refresh table gives the operator durable progress, and pending entries do not trigger background model calls.

| Scenario | Observed behavior |
| --- | --- |
| Operator stages a replacement during traffic | The previous published version continues serving. |
| A malformed replacement or publication transaction fails | The prior catalog remains intact. |
| Publication happens during a model call | The old draft cannot write a cache entry. One retry uses the new catalog. |
| A scheduled source becomes active without another publish command | The cache and saved case expire at the applicable boundary. |
| A source is withdrawn or an answer is no longer in scope | The hit and saved answer are withheld. The caller can open a fresh case. |
| A retrieved note contains instructions for the model | It arrives as data. Tool allowlists apply, and only operator-approved complete passages can serve as evidence for a policy quote. |
| Published return text disagrees with the executable policy | The graph escalates and the simulator blocks execution under a stale proposal. |

## Inspect the inputs the models receive

The following examples show the JSON data and tool message fields with generated call IDs omitted and the observation timestamp redacted to zero. System instructions come from [prompts.py](../support/prompts.py), with prompt version 3. The builders preserve the same role-specific output reserves and display Gemini text counts with estimated framing or UTF-8 estimates. [Phase 2 context budgets](PHASE_2.md)

**Triage.** An exact curated question skips the model. A paraphrase such as `What is standard shipping?` supplies the following data and the `Routing` response schema. The only optional field is `prior_customer_turns` when relevant. Triage receives no tools or passages.

```json
{"request":"What is standard shipping?"}
```

**Specialist.** The first policy call gets this envelope with empty evidence and only the `search_knowledge_base` tool schema. The model can send `{"query":"standard shipping"}`. After that tool runs, the envelope includes the evidence below. The complete matching assistant tool call and tool response also follow the envelope as separate messages. Their bytes count toward the evidence budget.

```json
{
  "request":"How long does standard shipping take?",
  "intent":"policy",
  "order_id":null,
  "evidence":[{
    "tool":"search_knowledge_base",
    "source_id":"knowledge:generation:8",
    "policy_version":null,
    "observed_at":0,
    "result":{
      "generation":8,
      "valid_until":null,
      "overflow":false,
      "passages":[{
        "citation":"KB-7",
        "document_id":"shipping",
        "version":1,
        "title":"Standard shipping",
        "topic":"shipping",
        "location":"Standard shipping · line 3",
        "url":null,
        "rule_version":null,
        "text":"Standard shipping takes five business days.",
        "public":true,
        "answerable":true,
        "score":6
      }]
    }
  }]
}
```

**Reviewer.** The reviewer receives the same JSON evidence envelope plus the draft string and the `Review` response schema. It receives no tool schemas or tool exchanges. The graph verifies the quote and citation before review and rechecks the source at release.

```json
{"draft":"{\"quote\":\"Standard shipping takes five business days.\",\"citation\":\"KB-7\"}"}
```

The model payloads exclude tenant and customer account IDs, publication authorization, credentials, raw uploads, local paths, and the complete graph state. Retrieval diagnostics in a staff case show counts and state, and published answers expose the verified public citation when applicable.

## Run the source-change demo

Start the app with the [README](../README.md). For an existing demo database, run `cli.py seed` once after upgrading to install the policy fixtures. You can use disposable paths with `SUPPORT_DB` and `CHECKPOINT_DB` for a repeatable demo. Run these commands in a second PowerShell terminal using the same database paths.

```powershell
.\.venv\Scripts\python.exe cli.py run "How long does standard shipping take?"
.\.venv\Scripts\python.exe cli.py run "How long does standard shipping take?"
.\.venv\Scripts\python.exe cli.py --user supervisor show SECOND_CASE_ID
```

Both results say five business days on fresh seed data. The second case shows `knowledge.cache` as `hit` and `model_turns` as zero. In the browser, the answer displays the paragraph, document title, version, and line citation. Use the CLI to inspect the cache and catalog diagnostics.

```powershell
$policyFile = Join-Path $env:TEMP 'support-demo-shipping-v2.md'
@'
# Standard shipping

Standard shipping takes three business days.
'@ | Set-Content -LiteralPath $policyFile -Encoding utf8
.\.venv\Scripts\python.exe cli.py kb-stage north shipping $policyFile --title "Standard shipping" --topic shipping --answerable
.\.venv\Scripts\python.exe cli.py kb-status north
.\.venv\Scripts\python.exe cli.py kb-publish north shipping 2
.\.venv\Scripts\python.exe cli.py run "How long does standard shipping take?"
.\.venv\Scripts\python.exe cli.py --user carol run "How long does standard shipping take?"
.\.venv\Scripts\python.exe cli.py kb-status north
```

Use the version returned by `kb-stage` in the publish command. While the replacement is staged, Alice still sees five days. After publication, her next case sees three days with the new version and a cache miss. A following case hits the refreshed answer. Carol still sees seven days. Reopening the original North case asks for a new case. On disposable demo data, `cli.py kb-withdraw north shipping` removes the source from current answers and causes the next shipping FAQ to abstain.

## Read, test, and explain

| Read | What to follow |
| --- | --- |
| [ingestion.py](../support/ingestion.py), [document_extract.py](../support/document_extract.py), and [knowledge_schema.py](../support/knowledge_schema.py) | `plain_blocks()`, `stage()`, `publish()`, `withdraw()`, and the database records |
| [knowledge.py](../support/knowledge.py) | `search()`, `use_cached()`, `publish_answer()`, and `read_release()` |
| [tools.py](../support/tools.py), [evidence.py](../support/evidence.py), and [knowledge_answers.py](../support/knowledge_answers.py) | Hidden scope, typed tool output, the cited quote check, and the conflict guard |
| [graph.py](../support/graph.py) and [service.py](../support/service.py) | `cached_policy`, `release_policy`, bounded regeneration, and the protected case view |
| [test_knowledge.py](../tests/test_knowledge.py) | Stale and late drafts, 4,000 old rows, cache reauthorization, scheduled changes, isolation, and injection |

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider tests/test_knowledge.py
```

The complete Windows Python 3.12 suite passed 102 tests, including 18 Phase 5 tests. A separate local-server CLI run verified the shipping update from five to three days, a cache hit, lazy refresh, South tenant isolation, and source withdrawal.

**Interview answer.** “The first policy request retrieves and reviews a cited passage. We can cache a small set of public FAQs within one tenant. Publishing a new source revision increments the catalog generation in the same transaction. New requests cannot see answers from the old generation, and an in-flight draft cannot refill it because the generation is checked again before write. We validate who can read the cited version and refresh popular questions on demand. In the demo, a single publish makes 4,000 old rows ineligible without deleting them.”

Phase 5 uses extractive English policy answers and a small lexical corpus. It relies on a trusted operator to approve source content and uses basic credential rejection as a safeguard. The offline reviewer does not measure live model relevance. The cache covers three curated FAQs, with no semantic key matching, automatic warming, or scheduled retention of old rows. OCR, tables, images, embeddings, and hybrid retrieval belong to Phase 6. Live Gemini and production-scale measurements are outside the Phase 5 verification.
