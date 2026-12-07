# Phase 3. Durable SQLite jobs and restart recovery

Phase 3 moves workflow execution off the HTTP request. FastAPI accepts the work and returns a run ID. A single local worker claims the saved run, invokes LangGraph, and writes an outcome. The browser and CLI can follow the run while it is queued, running, or waiting to retry.

## What was implemented

| Component | What it does | Where to read |
| --- | --- | --- |
| API and case submission | Authorize a new case, clarification reply, or approval decision. Return HTTP 202 after the run commits. | [app.py](../app.py), `CaseRuns` in [worker.py](../support/worker.py) |
| Run queue | Store status, attempts, scheduling, deadline, and cancellation. Claim or finish a run in a short SQLite transaction. | [jobs.py](../support/jobs.py) |
| Worker | Run jobs sequentially, retry selected failures, and recover abandoned claims only after obtaining exclusive ownership. | `BackgroundWorker` and `WorkerLock` in [worker.py](../support/worker.py) |
| Graph execution | Associate checkpoints with the active run, resume unfinished work, and recognize an already finished operation. | `execute_run()` in [service.py](../support/service.py), [graph.py](../support/graph.py) |
| Monitoring | Return scoped run status and tenant queue counts. Write redacted JSON events to the local server terminal. | [observability.py](../support/observability.py), [cli.py](../cli.py), [index.html](../index.html) |

## Follow a tracking request

1. Alice submits `Track ORD-1002`. FastAPI authenticates her. The application SQLite transaction creates the case and its initial run together. A successful submission returns `202 Accepted` with `thread_id` and `run_id`. The request can end before any model work starts.
2. The worker claims one due run and increments its attempt count. The claim transaction ends before the graph runs. A partial unique SQLite index allows only one queued, running, or retrying run for a case.
3. The worker rechecks the submitting user's tenant and role. It starts LangGraph with a run ID in the checkpoint state. LangGraph uses the case UUID as the durable thread key.
4. The graph uses a scoped shipping tool and reviews the answer. The worker confirms that the checkpoint for this run reached an end or a human pause. It then commits the run's outcome to application SQLite.
5. The browser or CLI polls the run. After completion, it loads the case to show the reviewed answer. If a worker is still running, the case endpoint reports progress and keeps partial checkpoint content private.

An eligible return or a missing order ID also completes its **run** when the graph reaches an interrupt. The **case** remains waiting for the supervisor or customer. A later reply is a new run on the same thread. Human waiting time uses no worker slot.

## Run states and cancellation

| State | What it means |
| --- | --- |
| `queued` | The application accepted the work. The worker has not claimed it. |
| `running` | The worker owns the current attempt. |
| `retry_wait` | A temporary failure or abandoned claim will be retried when due. |
| `completed` | The graph saved a final answer, escalation, or human pause. |
| `failed` | The worker exhausted its attempt budget or encountered a terminal execution error. |
| `cancelled` | The run stopped after a cancellation request. |
| `expired` | The deadline elapsed, or the next retry could not begin within it. |

An additional reply or decision while a run is active returns HTTP 409. A stale clarification ID still returns 409. Customers can cancel runs on their own cases, and supervisors can cancel runs in their tenant. Support agents have read-only access. Waiting work cancels immediately. During a model call, the worker checks cancellation when the call returns. SQLite arbitrates cancellation and completion in one write transaction. A non-successful terminal run leaves the case with a safe status and a new case is needed to continue.

## Retry and restart behavior

- **Transient failure.** A Gemini timeout, rate limit, transport failure, or selected service error can schedule a retry. The worker applies exponential backoff with jitter. The run allows at most three attempts and a 120-second deadline by default. Each live generation or token-count request has a 15-second provider timeout and one SDK attempt. The worker checks deadlines at graph and model boundaries. An in-flight call can finish after the deadline, and its late result is withheld.
- **Graceful shutdown or process crash.** The process holds an OS lock tied to the local application database. Stopping or killing the process releases it. A second live owner is rejected. The next exclusive owner reconciles rows still marked running. A run whose checkpoint already completed or paused is finalized without replay. Otherwise the worker schedules another attempt within the original deadline and attempt budget.
- **Checkpoint replay.** The application database is the authority for dispatch and terminal job status. The separate checkpoint database tracks progress inside the graph. A run ID saved in the checkpoint connects the records across the crash window between those two writes. On an unfinished run, LangGraph replays the failed or interrupted work from the saved checkpoint. A model call that returned just before a crash may still be repeated if its result was never checkpointed.
- **Terminal cases.** Failed, cancelled, and expired jobs leave no customer-visible partial draft. A graph-level escalation is a valid, completed run. This matters because a reviewer can reject a draft even though the worker operated correctly.

The worker owns one local application database on one host. File locking relies on a local filesystem. Cancellation and deadlines are cooperative boundaries. An operator must restart a worker that cannot continue after a queue error. [Phase 4](PHASE_4.md) extends this worker with simulated return execution, durable action keys, and receipt reconciliation.

## Run and observe it

Start the app from the [README](../README.md). Submit a request in the browser and watch **Case status**. When the run is active the browser polls its job status and shows its run ID, attempts, and cancellation control when permitted.

Use two PowerShell windows for the CLI. Submit without waiting in one, then substitute the returned run ID in the other.

```powershell
.\.venv\Scripts\python.exe cli.py --no-wait run "Track ORD-1002"
.\.venv\Scripts\python.exe cli.py watch RUN_ID
.\.venv\Scripts\python.exe cli.py run-status RUN_ID
.\.venv\Scripts\python.exe cli.py --user agent queue
```

Use `cli.py cancel RUN_ID` as the case owner or an authorized supervisor. The offline path can complete too quickly to cancel in a normal demo. The tests deliberately block a model response to verify cancellation while work is running.

With `python app.py`, the server terminal shows JSON events such as `run_queued`, `run_claimed`, `run_updated`, and `run_recovered`. Correlate the request ID, case ID, and run ID. Staff queue monitoring reports counts by state, the age of the oldest waiting run, and worker availability for their tenant. Request bodies, notes, model prompts, and job payloads are excluded from those logs. The browser and CLI use polling in this phase.

## Test and explain it

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

- [Queue and recovery tests](../tests/test_jobs.py) cover concurrent submissions, live monitoring during an in-flight call, cancellation, expiry, retry limits, provider error classification, and a real child process exiting before and after a checkpoint.
- [API tests](../tests/test_api.py) and [clarification tests](../tests/test_follow_up.py) cover asynchronous submission, ownership, stale replies, and reloading a case after restart.

For an interview, show a return waiting for approval, then submit tracking for a different case. The tracking case finishes while the return waits. Follow with this explanation:

> I save the case and work request together, then hand execution to a single local worker. Application SQLite records whether a run was accepted, retried, or completed. LangGraph's checkpoint records which workflow step is safe to resume. On restart, the worker uses the run ID to reconcile those two records before doing more work.

The offline and fault-injection tests verify application behavior. Live Gemini and performance under a production workload require separate validation.

Phase 3 passed 71 tests on Windows Python 3.12. CLI verification over loopback HTTP showed immediate submission, live status changes, and staff queue counts. Edge verified polling, cancellation, and a same-case clarification on desktop and mobile layouts.
