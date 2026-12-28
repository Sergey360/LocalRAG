import asyncio
import contextvars
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass

from localrag.domain.errors import ServiceError


@dataclass(slots=True)
class QueryTimings:
    queue_wait_ns: int | None = None
    corpus_filter_ns: int | None = None
    retrieval_ns: int | None = None


# The HTTP task and its worker share one object through copy_context().
# A worker finishing after a timeout still holds only its original request's timings.
query_timings: contextvars.ContextVar[QueryTimings | None] = contextvars.ContextVar("query_timings", default=None)
_query_deadline: contextvars.ContextVar[tuple[float, threading.Event] | None] = contextvars.ContextVar(
    "query_deadline", default=None)


def remaining_query_time() -> float | None:
    """Time left for the next operation, or None outside a managed query."""
    state = _query_deadline.get()
    if state is None:
        return None
    deadline, abandoned = state
    remaining = deadline - time.monotonic()
    if abandoned.is_set() or remaining <= 0:
        raise ServiceError("query_timeout", "The query deadline expired.", 504, True)
    return remaining


class OperationGate:
    """Protect admission, including work whose HTTP caller has gone away."""

    def __init__(self, max_queue_size: int):
        self.lock = threading.Lock()
        self.queries = 0
        self.admin_active = False
        self.max_queue_size = max_queue_size

    def admit_query(self):
        with self.lock:
            if self.admin_active:
                raise ServiceError("operation_conflict", "An administrative operation is active.", 409, True)
            if self.queries >= self.max_queue_size + 1:
                raise ServiceError("queue_full", "The query queue is full.", 429, True)
            self.queries += 1

    def release_query(self):
        with self.lock:
            self.queries -= 1

    def query_load(self) -> tuple[int, int, int]:
        """Return occupied execution slot, occupied waiting slots and waiting limit."""
        with self.lock:
            # Admission is released by the worker's Future, not by HTTP timeout.
            occupied = min(self.queries, 1)
            return occupied, self.queries - occupied, self.max_queue_size

    def admit_admin(self):
        with self.lock:
            if self.admin_active or self.queries:
                raise ServiceError("operation_conflict", "Another operation is active.", 409, True)
            self.admin_active = True

    def release_admin(self):
        with self.lock:
            self.admin_active = False

    @contextmanager
    def administration(self):
        self.admit_admin()
        try:
            yield
        finally:
            self.release_admin()


class SingleWorkerPool:
    """Start the one worker before putting any request in its queue."""

    def __init__(self, name: str):
        self._name = name
        self._lock = threading.Lock()
        self._pool: ThreadPoolExecutor | None = None
        self._closed = False

    def submit(self, function):
        with self._lock:
            if self._closed:
                raise RuntimeError("Cannot submit work after shutdown")
            if self._pool is None:
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=self._name)
                try:
                    # ThreadPoolExecutor can enqueue before Thread.start raises.
                    # Only a no-op can be left behind on a failed first start.
                    pool.submit(lambda: None)
                except BaseException:
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise
                self._pool = pool
            return self._pool.submit(function)

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._lock:
            self._closed = True
            pool = self._pool
        # A completion callback can still be running. Never join under the lock.
        if pool is not None:
            pool.shutdown(wait=wait, cancel_futures=cancel_futures)


class QueryExecutor:
    def __init__(self, gate: OperationGate):
        self.gate = gate
        self.pool = SingleWorkerPool("localrag-query")

    async def run(self, function, timeout: float):
        self.gate.admit_query()
        context = contextvars.copy_context()
        deadline = time.monotonic() + timeout
        abandoned = threading.Event()
        timings = query_timings.get()
        queued_at = time.perf_counter_ns() if timings is not None else 0

        def execute():
            # Only the worker's copy carries this deadline. Queue wait, search
            # and both possible generation calls share the original budget.
            _query_deadline.set((deadline, abandoned))
            if timings is not None:
                timings.queue_wait_ns = time.perf_counter_ns() - queued_at
            remaining_query_time()
            result = function()
            remaining_query_time()
            return result

        try:
            future = self.pool.submit(lambda: context.run(execute))
        except BaseException:
            self.gate.release_query()
            raise
        future.add_done_callback(lambda _: self.gate.release_query())
        wrapped = asyncio.wrap_future(future)
        # Consume exceptions even when the caller times out or disconnects.
        wrapped.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        try:
            return await asyncio.wait_for(asyncio.shield(wrapped), timeout=deadline - time.monotonic())
        except asyncio.TimeoutError:
            abandoned.set()
            # Keep the physical queue slot until the single worker consumes
            # this item. Cancelling a concurrent Future releases admission but
            # leaves its WorkItem in ThreadPoolExecutor's unbounded queue.
            # Repeated queued timeouts could otherwise grow that queue forever.
            raise ServiceError("query_timeout", "The query deadline expired.", 504, True) from None
        except asyncio.CancelledError:
            abandoned.set()
            raise

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
