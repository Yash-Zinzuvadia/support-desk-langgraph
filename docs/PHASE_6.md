# Phase 6. Document ingestion, OCR, and hybrid retrieval

The support desk can now answer with a cited table row, PDF page, Word section, web page, or scanned image region. The operator stages and inspects the source before publication. Customers keep using the same chat and the same read-only search tool.

## Follow the document to the answer

1. The operator stages a file or an explicitly permitted HTTPS page. SQLite records the source ID, revision, byte hash, tenant, audience, and effective dates. The current policy continues serving while parsing runs.
2. The parser extracts paragraphs, rows, and image text. Each block keeps its location and extraction method. Tables keep their column headers next to the values. Tesseract supplies word confidences for image text, and the app requires stronger confidence for numbers.
3. The pipeline writes chunks and their FTS5 index in one transaction after extraction. A problematic document appears as `failed` or `needs_review` in the local CLI. An operator may publish verified sections after inspecting a partial extraction. Flagged rows remain ineligible to support an answer.
4. The operator can build Gemini embeddings for the complete, approved public chunks. An unchanged normalized passage can reuse SQLite vectors in the same tenant and embedding configuration. The application holds no write lock while the provider works.
5. Publication advances the catalog generation. The specialist can search current scoped evidence, the reviewer checks the proposed quote, and the release step rechecks the selected version. A superseded, withdrawn, or unauthorized passage cannot support a new answer. The [Phase 5 explainer](PHASE_5.md) traces answer cache freshness.

### Supported extraction

| Source | Evidence and citation |
| --- | --- |
| UTF-8 TXT and Markdown | Paragraphs with line numbers and Markdown headings |
| Born-digital PDF | Page text and ruled-table rows with header and row number |
| Scanned or mixed PDF | OCR of scanned pages and sufficiently large image regions without selectable text |
| DOCX | Document-order paragraphs, headings, captions, table rows, and embedded PNG/JPEG text |
| PNG and JPEG | OCR with source image and confidence |
| Uploaded HTML and allowlisted HTTPS | Visible paragraphs, headings and simple tables, with the final URL for fetched pages |
| CSV and XLSX | Header and row pairs, with the sheet name for visible XLSX sheets |

Scans without an OCR executable report `ocr_unavailable`. Unsupported images, uncertain OCR, wide column gaps, merged or incomplete rows, and formula cells can trigger review. The correct recovery for a suspect number is to correct the source and stage another revision. For a mixed document, `kb-publish --accept-partial` can activate the usable material after inspection. A source marked answerable needs at least one complete, unflagged passage.

PDF rendering and richer parsing run in a separate, time-limited process. The current bounds are 8 MiB for binary input, 512 KiB for HTML, and 64 KiB for TXT, Markdown, and CSV. A PDF can have 12 pages. OCR accepts up to 6 million pixels per image and makes at most eight attempts per document, with a six-second subprocess timeout per attempt. Office archives have entry and expansion limits. Tables are bounded to 100 rows and 16 columns. A revision can yield at most 100 passages, each up to 620 UTF-8 bytes. [pdfplumber table extraction](https://pypi.org/project/pdfplumber/) · [Tesseract installation and language data](https://github.com/tesseract-ocr/tessdoc/blob/main/Installation.md)

Web ingestion accepts exact names from `SUPPORT_KB_ALLOWED_HOSTS`. It requires HTTPS on port 443, checks every redirect, resolves only public addresses, pins the connection to a checked address, and verifies the certificate against the original hostname. It limits the response type, size, redirects, and time. HTML scripts, forms, embedded resources, and hidden content stay out of extraction. Spreadsheet formulas and cached formula values are excluded. [openpyxl reader options](https://openpyxl.readthedocs.io/en/stable/tutorial.html)

## How the three searches work

| Strategy | How it ranks |
| --- | --- |
| Lexical | SQLite FTS5 matches literal terms. Local title and body matches determine rank. Within a revision, full body matches take precedence over passages that rely on the document title or location for some terms. |
| Dense | The query gets an embedding from the same model and dimensions as the published vectors. NumPy compares it against up to 2,000 eligible chunks using cosine similarity. |
| Hybrid | Reciprocal rank fusion combines each result's position in the lexical and dense lists. A passage that ranks well in both lists gains weight. |

Dense search filters approved public passages by tenant, version, and applicability before ranking. Index compatibility includes the provider, model, dimensions, and normalization version. Vector reuse is keyed by tenant and a hash of normalized passage text. A changed paragraph creates a new vector, while an unchanged paragraph can reuse one. Linking vectors to an already published revision can advance the catalog generation. Missing, incompatible, unavailable, or over-limit vector data falls back to lexical retrieval with a staff-visible status. A customer with applicable private policy also uses the lexical route. [Gemini embeddings](https://ai.google.dev/gemini-api/docs/embeddings)

The live app defaults to lexical search. Set `SUPPORT_KB_RETRIEVAL=hybrid` or `dense` to use the configured Gemini embeddings in Gemini mode for standalone policy questions. Tracking stays on its structured tool. Returns and exact cached FAQs stay on the fixed lexical path so their evidence and cache contracts are stable. The reviewer still checks grounding when a passage comes from a semantic match.

### Inspect what each model receives

Triage receives the versioned instructions and request, with bounded same-case customer text when relevant. It has no retrieval tools. The specialist receives the same request and case fields, the typed search schema, scoped evidence, and the paired tool message. The reviewer receives the request, source-tagged evidence, and the proposed draft. It has no tools. The existing 3 KiB tool output and 12 KiB evidence limits and each role's reserved output budget still apply. [Phase 5 role examples](PHASE_5.md#inspect-the-inputs-the-models-receive)

This is one redacted passage from a mixed PDF search. A hybrid lookup also records its requested and effective strategy and eligible and indexed counts in a compact retrieval envelope. Raw documents, image bytes, vectors, credentials, account IDs, and local paths stay outside model inputs.

```json
{
  "citation": "KB-17",
  "document_id": "scan-policy",
  "version": 1,
  "title": "Scanned shipping estimates",
  "topic": "shipping",
  "location": "Page 2",
  "url": null,
  "text": "Scanned shipping estimates are available in the app.",
  "public": true,
  "answerable": true,
  "rule_version": null,
  "kind": "ocr",
  "confidence": 96.6,
  "score": 9
}
```

## Run the demo on Windows

Install the updated Python dependencies using the [README](../README.md). The OCR tests and demo use Tesseract with English language data. The app detects the standard Windows install location. Set `SUPPORT_TESSERACT_EXE` when you use a different location.

```powershell
winget install --id UB-Mannheim.TesseractOCR --exact
```

Use fresh demo databases for a repeatable run. Start the server as usual. In a second terminal with the same database settings, create the mixed PDF fixture, stage it, and inspect its passages.

```powershell
$policyFile = Join-Path $env:TEMP 'support-mixed-policy.pdf'
.\.venv\Scripts\python.exe -B -c "import runpy,sys; from pathlib import Path; Path(sys.argv[1]).write_bytes(runpy.run_path('tests/test_ingestion_formats.py')['policy_pdf']('mixed'))" $policyFile
.\.venv\Scripts\python.exe cli.py kb-stage north scan-policy $policyFile --title "Scanned shipping estimates" --topic shipping --answerable
.\.venv\Scripts\python.exe cli.py kb-inspect north scan-policy 1
.\.venv\Scripts\python.exe cli.py kb-publish north scan-policy 1
.\.venv\Scripts\python.exe cli.py run "Scanned shipping estimates?"
```

Use the revision printed by `kb-stage` in the inspect and publish commands. The inspection shows native text on Page 1 and OCR text on Page 2. The case answers with the Page 2 citation. Ask as Carol to demonstrate tenant isolation. On disposable data, run `cli.py kb-withdraw north scan-policy` and reopen Alice's old case to see that the saved answer is withheld. In the same terminal, `kb-status north` shows versions, extraction states, errors, and FAQ refresh progress.

To stage a permitted public web page, configure its hostname and use the URL-specific command.

```powershell
$env:SUPPORT_KB_ALLOWED_HOSTS = 'sqlite.org'
.\.venv\Scripts\python.exe cli.py kb-stage-url north web-demo https://sqlite.org/ --title "SQLite site demo" --topic faq
.\.venv\Scripts\python.exe cli.py kb-inspect north web-demo 1
```

For live vector retrieval, configure `GEMINI_API_KEY` and the optional `GEMINI_EMBEDDING_MODEL` and `GEMINI_EMBEDDING_DIMENSIONS`. The defaults are `gemini-embedding-001` and 768 dimensions. Run `kb-embed` for each public revision you want in the dense index. It can run before publication or backfill a current revision.

```powershell
.\.venv\Scripts\python.exe cli.py kb-embed north scan-policy 1
.\.venv\Scripts\python.exe cli.py --user alice kb-search "where can I check my delivery estimate" --strategy hybrid
.\.venv\Scripts\python.exe -B -m support.retrieval_eval --provider gemini --repeats 1
```

The evaluation command builds a disposable corpus and sends only its fictional sources and questions to Gemini. The normal app's live mode also needs a configured chat model. Use the staff case's tool evidence to see the effective search strategy and coverage.

## Verification and interview notes

The offline comparison used six documents and eight labeled questions, with five repeats for latency measurements. Its fixed concept vectors are intentionally constructed to test the ranking code. These are local fixture measurements, with no model-provider latency.

| Strategy | Hit at 1 | Recall at 2 | p50 | p95 |
| --- | ---: | ---: | ---: | ---: |
| Lexical | 50% | 50% | 2.80 ms | 3.27 ms |
| Dense with fixture vectors | 100% | 100% | 3.46 ms | 4.57 ms |
| Hybrid with fixture vectors | 100% | 100% | 3.66 ms | 4.51 ms |

```powershell
.\.venv\Scripts\python.exe -B -m support.retrieval_eval --provider offline --repeats 5
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider
```

The full Windows Python 3.12 suite passed 141 tests. The loopback CLI demo verified mixed-PDF staging, the Page 2 OCR citation, tenant isolation, and withdrawal. Real Tesseract 5.4 and an allowlisted SQLite HTTPS response were also verified on Windows. The Gemini adapter was tested at the SDK boundary with synthetic responses for both embedding models. The live evaluation stopped at the missing API key.

| Read | Start with |
| --- | --- |
| [document_extract.py](../support/document_extract.py), [ocr.py](../support/ocr.py) | `extract()`, `pdf_blocks()`, and `recognized_block()` |
| [ingestion.py](../support/ingestion.py), [web_sources.py](../support/web_sources.py) | `stage()`, `publish()`, and `fetch_page()` |
| [embeddings.py](../support/embeddings.py), [retrieval_rank.py](../support/retrieval_rank.py) | `index_revision()`, `rank_vectors()`, and `fuse_ranks()` |
| [knowledge.py](../support/knowledge.py), [tools.py](../support/tools.py) | Scoped candidate selection and the shared search tool |
| [test_ingestion_formats.py](../tests/test_ingestion_formats.py), [test_hybrid.py](../tests/test_hybrid.py) | Real OCR, source safety, provider compatibility, and ranking verification |

**Interview answer.** “I separate ingestion from serving. Each revision is parsed into source-located passages, and flagged extraction needs review before publication. At query time, SQLite filters for the authorized current versions before FTS5 or vector ranking. Hybrid retrieval combines rank positions, then the assistant still has to cite a complete verified passage. We reuse compatible vectors for unchanged text and advance the catalog generation when knowledge changes.”

The phase covers text OCR and simple native tables. Complex scanned tables, handwriting, charts, and arbitrary HTML layouts need stronger extraction and validation. Exact vector scans are capped and measured on a small corpus. The operator triggers web ingestion and embedding builds explicitly. Withdrawn data is removed from serving and kept in local SQLite for the current retention policy.
