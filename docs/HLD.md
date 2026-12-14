# Retail Operations Intelligence high-level design

The [retail analytics design](RETAIL_ANALYTICS.md) covers the PostgreSQL and pgvector staff workflow. This document describes the case workflow.

The application is a local, fictional support desk for customers who need order tracking, store policy answers, or help requesting a return. Support agents can inspect case progress, and supervisors can authorize one simulated full-order return. A local operator publishes the policies those answers are grounded in.

| User | Required outcome |
| --- | --- |
| Customer | Track an owned order, get a current cited policy answer, and reply to a clarification in the same case |
| Agent | Inspect a same-tenant case, understand what evidence and budgets were used, and observe the local queue |
| Supervisor | Approve or decline an exact saved proposal and inspect the recorded outcome |
| Local operator | Stage text, tables, and scans, inspect extraction, publish revisions, and invalidate stale answers safely |

## Business rules

- Customer and tenant identity come from the server session. The model can propose tools only within the selected route. The case's server-owned scope controls access.
- Python calculates return eligibility from order facts and executable rules. An authenticated supervisor approves a particular proposal. Execution rechecks the current policy, order, approval, deadline, and proposal binding. SQLite enforces one fictional full-order return per tenant and order.
- A policy answer requires current, scoped evidence and a supported citation. The operator reviews extraction before publishing flagged material. A change to a tenant catalog invalidates prior cached answers in that tenant.
- Transient model and simulator failures have bounded retries. A return receipt survives a lost response. Escalation is a valid case outcome when evidence is missing, stale, or in conflict.

## Runtime

```mermaid
flowchart LR
    U[Browser or CLI] --> A[FastAPI and authenticated session]
    A --> Q[SQLite durable run queue]
    Q --> W[Single local worker]
    W --> G[LangGraph workflow]
    G --> P[Model adapters and scoped read tools]
    G --> H[Supervisor pause and simulated commerce]
    G --> C[(Checkpoint SQLite)]
    P --> D[(Application SQLite)]
    H --> D
    O[Local source operator] --> D
    A --> E[Authorized event stream and staff trace]
    E --> D
```

Application SQLite is the authority for cases, tenants, orders, runs, source versions, answer releases, return records, and audit events. Checkpoint SQLite stores workflow progress and pending interrupts. Each database commits independently. The worker reconciles an interrupted claim against the checkpoint and any durable simulator receipt.

The event stream exposes committed run progress and an authorized final case view. Staff trace exports show the requesting operation, steps, budget counts, provider usage metadata, and estimated cost when configured. HTTP logs use route templates and server-issued IDs. The default offline path requires no model API key.

## Local operating envelope

One worker owns the application database on one host. A browser or CLI can reconnect independently of the worker. Rate limits and a per-case active-run constraint bound work before execution. Local OCR, FTS5, and SQLite keep the demo runnable on Windows or in the optional Linux container. Provider calls, OCR, and document parsing have explicit bounds. [Low-level design](LLD.md) · [Operational walkthrough](PHASE_7.md) · [Architecture decisions](ARCHITECTURE_DECISIONS.md)
