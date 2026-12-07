"""Safe execution signals shared by model calls, the graph, and the worker."""


class RetryableProviderError(RuntimeError):
    """Carry a safe, classified provider error into the queue retry policy."""


class RetryableCommerceError(RuntimeError):
    """Retry a simulator call using the same durable idempotency key."""


class RunStopped(RuntimeError):
    """Stop at a safe boundary for cancellation, expiry, or worker shutdown."""
