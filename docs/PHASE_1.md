# Phase 1. Authenticated SQLite core

Phase 1 turned the original local demo into a customer support application with persistent case ownership. A customer can track an order or check return eligibility. A same-tenant supervisor can record a decision on an eligible case after a restart. Follow-up questions and explicit model budgets are covered in [Phase 2](PHASE_2.md).

## What was implemented

| Part | What it does | Where to read |
| --- | --- | --- |
| Authentication | Verifies an Argon2id password and issues an expiring session. SQLite stores the hash of the session token. | [auth.py](../support/auth.py) |
| Application data | Stores tenants, users, customers, orders, sessions, and case ownership. | [storage.py](../support/storage.py) |
| API and clients | Serves the local browser page and authenticated routes. The CLI uses the same API. | [app.py](../app.py), [cli.py](../cli.py) |
| Case service | Checks ownership before opening a checkpoint. Limits each role's response fields. | [service.py](../support/service.py) |
| Graph and tools | Route requests, execute scoped reads, calculate eligibility, review answers, and pause eligible cases. | [graph.py](../support/graph.py), [tools.py](../support/tools.py) |

## Follow a request

1. Alice signs in. The API looks up her server-side account from an HttpOnly cookie. SQLite gives her tenant and user IDs.
2. The service creates a case linked to Alice. Its UUID also locates the LangGraph thread.
3. Triage identifies tracking or a return. The specialist proposes a tool call. The graph validates its arguments before `ToolNode` executes it.
4. The order tool queries by tenant, customer, and order ID together. Alice and Carol can both have an `ORD-1001` and receive different results.
5. Python checks return eligibility using the demo rule and order facts. Review evaluates the draft. The graph can finish, escalate, or pause an eligible return.
6. A supervisor in Alice's tenant opens the case. The service checks the role and resumes the graph with the decision and authenticated supervisor ID. The approval node starts again at its interrupt and records the decision.

[Step-by-step return walkthrough](CODE_WALKTHROUGH.md) · [LangGraph concepts](LEARN_LANGGRAPH.md)

## Why there are two database files

- `data/support.sqlite` holds application records and decides who can access each case.
- `data/checkpoints.sqlite` holds the graph's execution state, including evidence and pending interrupts.
- The databases commit independently. A crash between case creation and the initial graph checkpoint can leave a case with unavailable workflow state. The API checks ownership before loading any checkpoint.

## Demonstrate and verify

Use the [README](../README.md) to seed and start the app. As Alice, track `ORD-1002` and then request a return for `ORD-1001`. Copy the latter case ID. Bob should receive “Case not found.” The support agent can inspect its evidence. Restart the app and load the same case as the supervisor to record the decision.

Phase 1 passed 41 tests on Windows Python 3.12. The tests cover the seeded access boundaries, invalid tool arguments, eligible and ineligible orders, and approval resume in a fresh Python process. The earlier CLI and Edge smoke tests exercised the authenticated endpoints. See [API tests](../tests/test_api.py) and [graph tests](../tests/test_workflow.py).

**Interview takeaway.** LangGraph saves where the workflow paused. The application decides who may resume it and which records any tool can read. Phase 1 stopped at the recorded decision. [Phase 4](PHASE_4.md) adds simulated execution and reconciliation.
