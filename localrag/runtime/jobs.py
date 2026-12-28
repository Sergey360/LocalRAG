import contextvars
import logging
import threading
import time
import uuid
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone

from localrag.domain.errors import ServiceError
from localrag.runtime.execution import SingleWorkerPool


current_job_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_job_id", default=None)


def now():
    return datetime.now(timezone.utc).isoformat()


class JobManager:
    """Bounded, process-local lifecycle. Restart loses jobs; no auto-retry."""

    def __init__(self, gate, retained=100, *, on_complete=None):
        self.gate = gate
        self.retained = retained
        self.on_complete = on_complete
        self.lock = threading.Lock()
        self.jobs = OrderedDict()
        self.pool = SingleWorkerPool("localrag-admin")

    def submit(self, kind, request_id, operation):
        self.gate.admit_admin()
        submitted_at = time.monotonic()
        job_id = str(uuid.uuid4())
        job = {"job_id": job_id, "kind": kind, "status": "queued", "created_at": now(),
               "started_at": None, "finished_at": None, "request_id": request_id,
               "result": None, "error": None}
        receipt = job.copy()  # The worker may finish before submit returns.
        context = contextvars.copy_context()
        context.run(current_job_id.set, job_id)
        published = False

        def publish_locked():
            # Either the worker starts first or submit returns first. Evict
            # older records only once, after acceptance, under the same lock.
            nonlocal published
            if not published:
                while len(self.jobs) >= self.retained:
                    self.jobs.popitem(last=False)
                self.jobs[job_id] = job
                published = True

        def execute():
            with self.lock:
                publish_locked()
                job.update(status="running", started_at=now())
            result = error = None
            try:
                result = context.run(operation)
            except BaseException as exc:
                error = exc if isinstance(exc, ServiceError) else ServiceError(
                    "operation_failed", "The operation failed.", 503, True)
                if not isinstance(exc, Exception):
                    raise
            finally:
                # A reader observing a terminal state can immediately submit
                # the next operation, unless another caller won admission.
                with self.lock:
                    try:
                        job.update(status="failed" if error else "succeeded", finished_at=now(),
                                   result=result, error=error.detail(request_id) if error else None)
                    finally:
                        self.gate.release_admin()
                # Publish before logging. A slow or broken handler must not
                # hold either lock, change the outcome or expose job contents.
                if self.on_complete is not None:
                    try:
                        self.on_complete(
                            job_id=job_id, kind=kind, request_id=request_id,
                            duration_seconds=time.monotonic() - submitted_at,
                            error_code=error.code if error else None,
                        )
                    except Exception:
                        logging.error("Failed to record administrative job completion")

        try:
            self.pool.submit(execute)
        except BaseException:
            self.gate.release_admin()
            raise
        with self.lock:
            publish_locked()
        return receipt

    def get(self, job_id):
        with self.lock:
            if job_id not in self.jobs:
                raise ServiceError("not_found", "Job was not found.", 404)
            return deepcopy(self.jobs[job_id])

    def close(self):
        self.pool.shutdown(wait=False)
