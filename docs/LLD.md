# Retail Operations Intelligence case workflow design

## Run and event delivery

```mermaid
sequenceDiagram
    participant C as Browser or CLI
    participant A as FastAPI
    participant D as Application SQLite
    participant W as Local worker
    C->>A: Submit a case
    A->>D: Authorize and admit, then insert case and run
    D-->>A: Commit queued state and event 1
    A-->>C: HTTP 202 with run ID
    C->>A: Open SSE with optional Last-Event-ID
    W->>D: Claim and commit running event
    A-->>C: Replay committed run events in order
    W->>W: Execute graph or pause, save checkpoint
    W->>D: Commit terminal run state and event
    A->>A: Recheck session and normal case-view rules
    A-->>C: Final case event and done
```

| Contract | Behavior |
| --- | --- |
| `POST /api/run`, `/api/follow-up`, `/api/resume` | Return 202 after commit. Concurrent continuations return 409. Admission limits return 429 and `Retry-After`. |
| `GET /api/runs/{run_id}/events` | Owner or same-tenant staff. Numeric event IDs are local to the run. Resume after the last fully consumed event. |
| `run` event | Sequence, status, attempts, safe reason, cancellation, and timing. Status rows are written transactionally with the run. |
| `case` event | Fresh authorized answer, citations, and receipt when applicable. Only the case's latest settled run can send it. |
| `done` and `access_ended` | End the stream after a settled run or lost session access. Transient disconnection leaves the run intact. |
| `GET /api/runs/{run_id}/trace` | Same-tenant staff. Redacted event history, checkpoint diagnostics where applicable, and provider-call usage. |
| `GET /health` and `GET /ready` | Worker availability and local readiness, respectively. Readiness checks both SQLite files and the presence of a seeded customer. |

The browser uses native EventSource and falls back to status polling on persistent interruptions. The CLI `events` command remembers its last complete frame. The server does short reads between 250 ms checks, sends five-second heartbeat comments, and rotates the connection after 25 seconds. Browser sessions are rechecked between batches and before final delivery. No SQLite transaction spans a stream or a model call.

## Persistence boundaries

| Table or store | Function and invariants |
| --- | --- |
| `users`, `customers`, `sessions`, `cases`, `orders` | Authentication and ownership. Case scope survives browser reconnection. |
| `runs`, `run_events` | Durable dispatch and replay. One active run per case. Admission and insert share a write transaction. SQLite triggers record state transitions. |
| `login_windows` | Local per-address login cap before password hashing. Expired records are reclaimed on subsequent login checks. |
| `provider_observations` | Provider call timing, counts, and configured cost estimates by run and attempt. |
| Checkpoint `checkpoints` and `writes` | LangGraph node state, tool exchanges, evidence, and pending human interactions. |
| `knowledge_documents`, chunks, FTS5, and vectors | Source revisions and processing metadata. Read filters run before ranking. |
| `knowledge_catalog`, `knowledge_answers`, `knowledge_releases` | Tenant generation, reviewed reuse, and durable result freshness checks. |
| `return_proposals`, `return_decisions`, `return_actions`, `commerce_returns`, `return_audit` | Approval and simulator commits with idempotency, business uniqueness, and an append-only local audit trail. |

## Source freshness and return replay

```mermaid
flowchart LR
    S[Stage and inspect] --> P[Publish revision and advance generation]
    P --> R[Search current scoped passages]
    R --> V[Validate exact quote and review]
    V --> F[Fresh publication check]
    F -->|Current| C[Record answer and eligible cache entry]
    F -->|Changed once| R
    F -->|Changed again| E[Escalate]
```

A new generation invalidates old cache keys even if a change comes from a previously uncited source. Passage checks on cache access and final delivery enforce audiences and dates. Returns bind the published policy passage into the proposal fingerprint. If commerce committed before the app saw the result, recovery looks up the same idempotency key and records the one existing receipt. [Phase 4](PHASE_4.md) · [Phase 5](PHASE_5.md) · [Phase 6](PHASE_6.md)
