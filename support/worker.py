"""Submit authorized runs and process them with one recoverable local worker."""

import os
from pathlib import Path
from random import uniform
from threading import Event, Thread
from uuid import uuid4

from .jobs import ACTIVE, RunQueue, public_run
from .observability import log_worker
from .run_errors import RetryableCommerceError, RetryableProviderError, RunStopped
from .service import CaseStateConflict, SupportService, check_pause, checked_message, checkpoint_finished, continuation_value
from .storage import Actor, CaseForbidden, CaseNotFound

CASE_RUN_MESSAGES = {
    'queued': 'Your request is queued.',
    'running': 'Your request is being investigated.',
    'retry_wait': 'Your request is waiting for a retry.',
    'cancelled': 'This run was cancelled. Start a new case to continue.',
    'expired': 'This run reached its time limit. Start a new case to continue.',
    'failed': 'This run could not finish. Start a new case or contact support.',
}
RETRY_REASONS = frozenset({'provider_throttled', 'provider_timeout', 'provider_unavailable',
                           'commerce_unavailable', 'commerce_response_lost'})


class CaseRuns:
    """Connect authorized case operations to the durable queue."""

    def __init__(self, service: SupportService, queue: RunQueue):
        """Share the case store and workflow service with the local worker."""
        self.service = service
        self.queue = queue

    def start(self, actor: Actor, message: str, mode: str, request_id: str) -> dict:
        """Submit a new case without waiting for the graph."""
        result = self.queue.submit(actor, str(uuid4()), 'start',
                                   {'message': checked_message(message), 'mode': mode}, request_id)
        log_worker('run_queued', result, request_id=request_id)
        return result

    def resume(self, actor: Actor, thread_id: str, operation: str, value, request_id: str,
               *, clarification_id=None) -> dict:
        """Validate the current pause and enqueue its continuation."""
        self.service.store.case_scope(thread_id, actor)
        # Authorize and sanitize before saving data in the queue.
        value = continuation_value(actor, operation, value)
        if operation == 'human_approval':
            value.pop('supervisor_id')
        previous = self.queue.latest(thread_id)
        if previous and previous['status'] in ACTIVE:
            raise CaseStateConflict('This case already has an active run.')
        if previous and previous['status'] != 'completed':
            raise CaseStateConflict('This case ended after a failed, cancelled, or expired run.')
        check_pause(self.service.snapshot(thread_id), operation, clarification_id, decision=value)
        result = self.queue.submit(actor, thread_id, operation,
                                   {'value': value, 'clarification_id': clarification_id}, request_id,
                                   previous_id=previous['id'] if previous else None)
        log_worker('run_queued', result, request_id=request_id)
        return result

    def inspect(self, actor: Actor, thread_id: str) -> dict:
        """Hide partial results and expose the case view after a completed run."""
        self.service.store.case_scope(thread_id, actor)
        for _ in range(2):
            before = self.queue.latest(thread_id)
            if before and before['status'] != 'completed':
                run = public_run(before)
                details = self.service.returns.case_details(thread_id, staff=actor.role != 'customer') if run['status'] not in ACTIVE else {}
                answer = CASE_RUN_MESSAGES[run['status']]
                if receipt := details.get('return_id'):
                    answer = f'Simulated return {receipt} was created before this run stopped. No refund was issued.'
                return {'thread_id': thread_id, 'status': run['status'],
                        'answer': answer, 'run_id': run['run_id'], **details}
            result = self.service.inspect(actor, thread_id)
            after = self.queue.latest(thread_id)
            if (before['id'] if before else None) == (after['id'] if after else None):
                return result
        raise CaseStateConflict('This case changed. Reload it and try again.')


class WorkerLock:
    """Use a local OS file lock that is released when its process exits."""

    def __init__(self, db_path: Path):
        """Bind the worker lock to the application database's canonical path."""
        path = db_path.resolve()
        self.path = path.with_name(path.name + '.worker.lock')
        self.handle = None

    def acquire(self):
        """Refuse a second owner before any recovery or execution starts."""
        handle = self.path.open('a+b')
        try:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            handle.close()
            raise RuntimeError('Another worker owns this application database, or its lock is unavailable.') from error
        self.handle = handle

    def release(self):
        """Close the handle to unlock the file. Keep the lock file path stable."""
        if self.handle is not None:
            self.handle.close()
            self.handle = None


class BackgroundWorker:
    """Run one job at a time and reconcile claims left by a dead process."""

    def __init__(self, service: SupportService, queue: RunQueue, *, poll_seconds=0.2, retry_base=0.5):
        """Configure local polling and exponential backoff for retryable failures."""
        self.service = service
        self.queue = queue
        self.poll_seconds = poll_seconds
        self.retry_base = retry_base
        self.stop_event = Event()
        self.lock = WorkerLock(queue.store.path)
        self.thread = Thread(target=self._loop, name='support-worker', daemon=True)

    def start(self):
        """Recover abandoned claims only after acquiring exclusive worker ownership."""
        self.lock.acquire()
        try:
            for run in self.queue.claimed():
                self._recover(run)
            self.thread.start()
        except BaseException:
            self.lock.release()
            raise

    def stop(self):
        """Stop claiming new work and keep ownership until the current run stops."""
        self.stop_event.set()
        self.thread.join()
        self.lock.release()

    def _recover(self, run):
        """Recognize persisted completion before scheduling an abandoned retry."""
        if run['operation'] == 'human_approval':
            self.service.returns.reconcile(run['thread_id'])
        if not self.queue.stop_reason(run['id']) and checkpoint_finished(
            self.service.snapshot(run['thread_id']), run['id'],
        ):
            result = self.queue.finish(run['id'], 'completed', 'checkpoint_reconciled')
        else:
            result = self.queue.finish(run['id'], 'retry_wait', 'worker_restarted')
        log_worker('run_recovered', public_run(result), request_id=run['request_id'])

    def _loop(self):
        """Process claimed rows and exit visibly if the queue becomes unusable."""
        log_worker('worker_started')
        try:
            while not self.stop_event.is_set():
                if run := self.queue.claim():
                    self._execute(run)
                else:
                    self.stop_event.wait(self.poll_seconds)
        except Exception:
            log_worker('worker_error', level='error')
        finally:
            log_worker('worker_stopped')

    def _execute(self, run):
        """Run a claim, classify errors, and persist its final or retry status."""
        run_id = run['id']
        log_worker('run_claimed', public_run(run), request_id=run['request_id'])

        def guard():
            """Stop locally without holding a SQL transaction across model work."""
            if self.stop_event.is_set():
                raise RunStopped('worker_shutdown')
            if reason := self.queue.stop_reason(run_id):
                raise RunStopped(reason)

        status, reason, delay = 'completed', None, 0
        try:
            self.service.execute_run(run, guard)
        except RunStopped as error:
            if str(error) == 'worker_shutdown':
                # The next exclusive owner reconciles this claim after shutdown.
                log_worker('run_interrupted', public_run(run), request_id=run['request_id'])
                return
            status, reason = 'failed', 'run_stopped'
        except (RetryableProviderError, RetryableCommerceError) as error:
            delay = min(15, self.retry_base * 2 ** (run['attempts'] - 1))
            if delay:
                delay += uniform(0, delay / 4)
            reason = str(error) if str(error) in RETRY_REASONS else 'provider_unavailable'
            status = 'retry_wait'
        except (CaseForbidden, CaseNotFound):
            status, reason = 'failed', 'access_changed'
        except CaseStateConflict:
            status, reason = 'failed', 'case_state_changed'
        except Exception:
            status, reason = 'failed', 'execution_error'
        if run['operation'] == 'human_approval' and status != 'completed':
            # A stopped or failed job can still have a receipt from the simulator.
            self.service.returns.reconcile(run['thread_id'])
        result = self.queue.finish(run_id, status, reason, delay=delay)
        log_worker('run_updated', public_run(result), request_id=run['request_id'])
