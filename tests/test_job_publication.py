"""Worker admission and job visibility. No ASGI host or model operations."""
import asyncio
from copy import deepcopy
from threading import Event, Thread
import unittest
from unittest.mock import patch

from localrag.domain.errors import ServiceError
from localrag.runtime.execution import OperationGate, QueryExecutor
from localrag.runtime.jobs import JobManager, current_job_id


class JobPublicationTests(unittest.TestCase):
    def setUp(self):
        self.gate = OperationGate(0)
        self.manager = JobManager(self.gate)
        self.addCleanup(self.manager.pool.shutdown, wait=True)

    def test_terminal_snapshots_are_complete_and_release_admission(self):
        # Record what a reader could see on each unlock. Run inline so even
        # the fastest worker finishes before submit() returns its receipt.
        observed = []
        manager, lock = self.manager, self.manager.lock

        class RecordingLock:
            def __enter__(self):
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()
                for row in manager.jobs.values():
                    observed.append((deepcopy(row), manager.gate.admin_active))

        def fail():
            raise RuntimeError("private-failure")

        for terminal, op in (("succeeded", lambda: {"model": "fixture"}), ("failed", fail)):
            with self.subTest(status=terminal):
                observed.clear()
                with patch.object(self.manager, "lock", RecordingLock()), patch.object(
                    self.manager.pool, "submit", side_effect=lambda run: run()
                ):
                    receipt = self.manager.submit("model_pull", "request", op)
                self.assertEqual(receipt["status"], "queued")
                for field in ("started_at", "finished_at", "result", "error"):
                    self.assertIsNone(receipt[field])
                states = [(row, busy) for row, busy in observed if row["job_id"] == receipt["job_id"]]
                self.assertTrue(any(row["status"] == "running" and busy for row, busy in states))
                first, busy = next((row, busy) for row, busy in states if row["status"] == terminal)
                self.assertTrue(first["started_at"] and first["finished_at"])
                self.assertFalse(busy)
                self.assertEqual(first, self.manager.get(receipt["job_id"]))
                if terminal == "succeeded":
                    self.assertEqual(first["result"], {"model": "fixture"})
                    self.assertIsNone(first["error"])
                else:
                    self.assertIsNone(first["result"])
                    self.assertEqual(first["error"]["request_id"], "request")
                    self.assertEqual(first["error"]["code"], "operation_failed")
                    self.assertNotIn("private-failure", str(first))

    def test_completion_observer_is_isolated_from_results_and_worker_context(self):
        manager = self.manager
        inside, observations = [], []

        def operation():
            inside.append(current_job_id.get())
            return {"private": "do-not-log"}

        def observe(**fields):
            observations.append((manager.lock.locked(), self.gate.admin_active, current_job_id.get(), fields))
            raise RuntimeError("private-observer-error")

        manager.on_complete = observe
        with patch.object(manager.pool, "submit", side_effect=lambda run: run()), self.assertLogs(level="ERROR") as log:
            receipt = manager.submit("index_rebuild", "request", operation)
        job_id = receipt["job_id"]
        self.assertEqual(inside, [job_id])
        self.assertIsNone(current_job_id.get())
        (locked, busy, current, fields), = observations
        self.assertEqual((locked, busy, current), (False, False, None))
        self.assertGreaterEqual(fields.pop("duration_seconds"), 0)
        self.assertEqual(fields, dict(job_id=job_id, kind="index_rebuild", request_id="request", error_code=None))
        self.assertNotIn("private", str(log.output))
        self.assertEqual(manager.get(job_id)["status"], "succeeded")
        self.assertEqual(manager.get(job_id)["result"], {"private": "do-not-log"})

    def test_service_error_keeps_safe_detail_and_original_request_id(self):
        def operation():
            raise ServiceError("dependency_unavailable", "Model pull failed.", 503, True)

        with patch.object(self.manager.pool, "submit", side_effect=lambda run: run()):
            receipt = self.manager.submit("model_pull", "request", operation)
        row = self.manager.get(receipt["job_id"])
        self.assertEqual(row["error"], {"code": "dependency_unavailable", "message": "Model pull failed.",
                                         "request_id": "request", "retryable": True})
        self.assertEqual(row["status"], "failed")
        self.assertFalse(self.gate.admin_active)

    def test_running_work_excludes_another_job_then_allows_a_successor(self):
        started, release = Event(), Event()

        def run():
            started.set()
            release.wait(5)
            return {"model": "fixture"}

        try:
            job = self.manager.submit("model_pull", "first", run)
            self.assertTrue(started.wait(3))
            self.assertEqual(self.manager.get(job["job_id"])["status"], "running")
            with self.assertRaises(ServiceError) as caught:
                self.manager.submit("model_delete", "conflict", run)
            self.assertEqual(caught.exception.status, 409)
        finally:
            release.set()
        self.manager.pool.submit(lambda: None).result(timeout=3)
        self.assertEqual(self.manager.get(job["job_id"])["status"], "succeeded")
        self.assertEqual(self.manager.submit("model_delete", "next", run)["status"], "queued")

    def test_rejected_submission_drops_record_and_releases_gate(self):
        with patch.object(self.manager.pool, "submit", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.manager.submit("index_rebuild", "rejected", lambda: {})
        self.assertEqual(len(self.manager.jobs), 0)
        with self.gate.administration():
            self.assertTrue(self.gate.admin_active)

    def test_worker_start_failure_does_not_run_rejected_operations_on_recovery(self):
        manager = self.manager
        calls, completed = [], []
        manager.on_complete = lambda **fields: completed.append(fields["request_id"])
        with patch.object(Thread, "start", side_effect=RuntimeError("start failed")):
            for attempt in range(3):
                with self.assertRaises(RuntimeError):
                    manager.submit("index_rebuild", str(attempt), lambda: calls.append("rejected"))
                self.assertFalse(self.gate.admin_active)
                self.assertFalse(manager.jobs)

        def accepted():
            calls.append("accepted")
            return {"model": "fixture"}

        receipt = manager.submit("model_pull", "accepted", accepted)
        manager.pool.shutdown(wait=True)
        self.assertEqual(calls, ["accepted"])
        self.assertEqual(completed, ["accepted"])
        self.assertEqual(manager.get(receipt["job_id"])["status"], "succeeded")
        self.assertFalse(self.gate.admin_active)

    def test_rejected_submission_keeps_previous_results_until_next_acceptance(self):
        manager = self.manager
        manager.retained = 2
        with patch.object(manager.pool, "submit", side_effect=lambda run: run()):
            ids = [manager.submit("index_rebuild", str(i), lambda: {})["job_id"] for i in range(2)]
        before = [manager.get(key) for key in ids]
        with patch.object(manager.pool, "submit", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                manager.submit("index_rebuild", "rejected", lambda: {})
        self.assertEqual(list(manager.jobs), ids)
        self.assertEqual([manager.get(key) for key in ids], before)
        receipt = manager.submit("index_rebuild", "accepted", lambda: {})
        manager.pool.shutdown(wait=True)
        self.assertEqual(list(manager.jobs), [ids[1], receipt["job_id"]])
        self.assertEqual(manager.get(ids[1]), before[1])
        with self.assertRaises(ServiceError) as error:
            manager.get(ids[0])
        self.assertEqual(error.exception.status, 404)

    def test_receipt_is_visible_while_previous_completion_handler_is_busy(self):
        manager = self.manager
        manager.retained = 1
        logging_started, release = Event(), Event()
        calls = []

        def on_complete(**fields):
            if fields["request_id"] == "first":
                logging_started.set()
                release.wait(5)

        manager.on_complete = on_complete
        try:
            first = manager.submit("index_rebuild", "first", lambda: {})
            self.assertTrue(logging_started.wait(3))
            self.assertEqual(manager.get(first["job_id"])["status"], "succeeded")
            next_job = manager.submit("index_rebuild", "next", lambda: calls.append("next") or {})
            self.assertEqual(manager.get(next_job["job_id"]), next_job)
            self.assertEqual(list(manager.jobs), [next_job["job_id"]])
            self.assertFalse(calls)
            self.assertTrue(self.gate.admin_active)
        finally:
            release.set()
            manager.pool.shutdown(wait=True)
        self.assertEqual(calls, ["next"])
        self.assertEqual(manager.get(next_job["job_id"])["status"], "succeeded")
        self.assertFalse(self.gate.admin_active)

    def test_shutdown_before_first_submission_cannot_start_a_worker(self):
        self.manager.close()
        with patch.object(Thread, "start", side_effect=AssertionError("unexpected worker")):
            with self.assertRaises(RuntimeError):
                self.manager.submit("index_rebuild", "late", lambda: {})
        self.assertFalse(self.manager.jobs)
        self.assertFalse(self.gate.admin_active)

    def test_worker_recovery_skips_all_rejected_queries(self):
        executor = QueryExecutor(self.gate)
        self.addCleanup(executor.pool.shutdown, wait=True)
        calls = []

        async def submit():
            with patch.object(Thread, "start", side_effect=RuntimeError("start failed")):
                for _ in range(3):
                    with self.assertRaises(RuntimeError):
                        await executor.run(lambda: calls.append("rejected"), timeout=3)
                    self.assertEqual(self.gate.query_load(), (0, 0, 0))
            await executor.run(lambda: calls.append("accepted"), timeout=3)

        asyncio.run(submit())
        self.assertEqual(calls, ["accepted"])
        self.assertEqual(self.gate.query_load(), (0, 0, 0))
