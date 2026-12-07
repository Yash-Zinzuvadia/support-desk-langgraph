# Phase 4. Proposal-bound simulated returns

Phase 4 takes an eligible return through an authenticated supervisor decision and creates a fictional return record in SQLite. The confirmation comes from the recorded simulator receipt. The application moves no money and connects to no commerce provider.

[Phase 5](PHASE_5.md) adds the current published return-policy passage to the proposal fingerprint and rechecks that citation before the simulator creates a record.

## Read the implementation

| Part | What it does | Where to read |
| --- | --- | --- |
| Prepare the proposal | Save one immutable proposal for the authorized case after the graph checks eligibility and evidence. | `prepare_return` in [graph.py](../support/graph.py), `ReturnWorkflow.prepare()` in [returns.py](../support/returns.py) |
| Approve or decline | Require the proposal ID and SHA-256 digest shown to the supervisor. Record the authenticated identity and one decision. | [schemas.py](../support/schemas.py), `check_pause()` in [service.py](../support/service.py), `ReturnWorkflow.decide()` in [returns.py](../support/returns.py) |
| Execute and reconcile | Persist an idempotency key, recheck conditions, create one simulator record, and save the actual receipt. | `ReturnWorkflow.execute()`, `SimulatedCommerce.create_return()`, and `reconcile()` in [returns.py](../support/returns.py) |
| Recover the case | Reconcile saved receipts after a restart or certain interrupted job outcomes, then apply the queue retry policy. | [worker.py](../support/worker.py) |
| Persist the evidence and audit | Store proposals, decisions, action status, simulator receipts, and append-only audit events. | `RETURN_SCHEMA` in [storage.py](../support/storage.py) |

## Follow one return

1. Alice requests a return for `ORD-1001`. Order reads and eligibility checks still use the case's authenticated customer scope. The specialist proposes read-only tools as before.
2. The eligible reviewed case reaches `prepare_return`. It reads the current order and compares it with the reviewed evidence. It saves the proposed full-order action, case and order scope, policy version and fingerprint, selected evidence, and a 15-minute expiry. The SHA-256 digest binds these fields, the proposal ID, and the time fields.
3. The graph calls `interrupt()` after the proposal is saved. The supervisor can see the action, order, policy version, expiry, and fingerprint. The browser sends the exact proposal ID and digest currently shown. The CLI requires both values explicitly. The API validates case access, supervisor role, and the current pause before it queues the decision.
4. The approval node resumes and saves the decision with the authenticated supervisor's ID. It has no writes before `interrupt()`. Replaying the same accepted decision uses the existing record. Decline ends the case without submitting a simulated action.
5. For an approval, the action node records a stable key derived from the proposal ID. Inside the simulator's write transaction, the simulator checks the existing receipt for that key. For a new request it validates the durable approval, current supervisor role and tenant, case and order scope, expiry, current order facts, policy, and run cancellation/deadline before inserting. The returned ID looks like `RET-…`.
6. The workflow records the receipt and publishes the confirmation from it. A changed order or policy blocks the action. The customer can open a new case for a fresh proposal and approval. One full-order return per tenant and order is a deliberate demo business rule.

## Why retries cannot create a second return

The simulator and application workflow use different commits in the same application SQLite file. First, the simulator commits a `commerce_returns` row. Then the application records that receipt in `return_actions`. LangGraph saves its checkpoint separately. A worker can stop between any of those writes.

| Failure point | What the next attempt does |
| --- | --- |
| Before the simulator commits | Rechecks the approved proposal and uses the already-persisted key. If the problem goes away, it creates the return once. |
| After the simulator commits and before the application records completion | Finds the receipt by key and proposal digest. Reconciliation persists the actual result and its audit event. |
| After the action is recorded and before LangGraph saves the result | The action node sees the completed record and returns the saved ID. |
| A different case gets approved for the same order | The unique tenant/order constraint blocks a second full-order return, even though the proposal keys differ. |
| The job is cancelled after the simulator has committed | Recovery still records the receipt. The case can say the run was cancelled and show that the simulated return already exists. |

An idempotency key is a stable identifier for a particular action. The simulator uses a unique constraint to prevent repeating the same key. The tenant/order constraint protects the business rule across different keys. The receipt is authoritative for what occurred. A checkpoint records progress through the workflow. [SQLite UPSERT](https://sqlite.org/lang_upsert.html) · [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)

## Observe it in the browser or CLI

Start the app using the [README](../README.md). Sign in as `alice` and request `Return ORD-1001` using fresh seed data. Copy the case ID. Sign in as `supervisor`, load it, and expand **Proposal fingerprint**. After approving, load **Return audit events**. A successful case records `proposal_created`, `approved`, `action_started`, and `action_completed`. The audit records proposal and actor IDs where applicable, event time, and a safe reason for blocked actions. Supervisor notes stay private.

From the CLI, substitute the values exposed in the supervisor's saved case view.

```powershell
.\.venv\Scripts\python.exe cli.py run "Return ORD-1001"
.\.venv\Scripts\python.exe cli.py --user supervisor show CASE_ID
.\.venv\Scripts\python.exe cli.py --user supervisor resume CASE_ID approve --proposal-id PROPOSAL_ID --proposal-digest PROPOSAL_DIGEST
.\.venv\Scripts\python.exe cli.py --user agent show CASE_ID
```

Use three distinct demo outcomes.

- **Normal success.** With fresh data and the default configuration, approve once and observe the receipt ID.
- **Lost response after success.** Before starting the server, set `$env:SUPPORT_COMMERCE_FAILURE = 'after_commit_once'`. On a fresh order, approval makes the first simulator call commit and report a lost response. The run logs show `commerce_response_lost` and a retry. Reconciliation restores the same receipt. Set the variable to `'none'` for later normal runs.
- **Failure before commit.** Set the variable to `'before_commit'` before starting the server. The worker retries within its budget and reports failure without a receipt. A pending action record shows work was attempted. The simulator contains no committed return for that proposal.

The simulator's full-order uniqueness means a second success on the same seeded order needs separate demo data. Use a fresh pair of SQLite files via `SUPPORT_DB` and `CHECKPOINT_DB` and run `cli.py seed` against that pair. Your existing data remains available in its original files.

## Verify and explain the tradeoffs

Run `.\.venv\Scripts\python.exe -m pytest -q`. [Return tests](../tests/test_returns.py) cover forged or mismatched proposals, expired approvals, changed rules and order facts, role revocation, decline, duplicate full-order returns, controlled outages, and real subprocess crashes after simulator commit. [API tests](../tests/test_api.py) and [workflow tests](../tests/test_workflow.py) verify that the normal entry points still work.

Two things to be precise about in an interview:

- The proposal fingerprint detects changes to the saved terms. It uses SHA-256 over canonical JSON. It is separate from identity verification, which depends on the authenticated supervisor and the database role checks.
- The policy version identifies the executable rule. Developers must advance it when rule behavior changes. The proposal also hashes the current rule data so a change to those values invalidates an older proposal.
- The audit table rejects updates and deletions through SQLite triggers. An administrator with access to the database file can still alter the database. This is an application audit trail and has no external tamper-evident storage.

The app migrates existing application SQLite files on startup. Completed older cases remain readable. Earlier paused workflows are incompatible with the new proposal-bound approval contract and require a new case. The simulator is local. This phase verifies the transaction boundaries and retry behavior without live Gemini or a real commerce integration.

Phase 4 passed 84 tests on Windows Python 3.12. Loopback CLI verification created a simulated return with the lost-response fault enabled and observed two attempts and one saved receipt. Edge verified the supervisor's proposal and audit views and the receipt at mobile width.
