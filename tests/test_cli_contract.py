"""Wire compatibility between server schemas and the dependency-free CLI."""
from io import BytesIO
from unittest import TestCase
from unittest.mock import Mock, patch

from localrag import cli
from localrag.domain.models import IndexStatus, Job, ModelList, RoleList, SafeConfig
from localrag.runtime.execution import OperationGate
from localrag.runtime.jobs import JobManager


class ClientContractTests(TestCase):
    def check_response(self, command, model, status=200):
        response = BytesIO(model.model_dump_json().encode())
        response.status = status
        opener = Mock()
        opener.open.return_value = response
        config = {"server": "http://example.test", "api_key": "test-key", "timeout": 1, "request_id": "test"}
        actual = cli.execute(cli.parser().parse_args(command), config, opener)
        opener.open.assert_called_once()
        self.assertEqual(actual, model.model_dump(mode="json"))

    def test_server_read_models(self):
        self.check_response(["index", "status"], IndexStatus(
            status="no_documents", ready=False, indexed_file_count=0, index_revision=None, needs_reindex=True))
        self.check_response(["models", "list"], ModelList(
            default_model="test", models=[{"name": "test", "available": False}]))
        self.check_response(["roles", "list"], RoleList(
            default_role="analyst", roles=[{"id": "analyst", "name": "Аналитик", "custom": False}],
            styles=["balanced"], languages=["ru"]))
        self.check_response(["config", "show"], SafeConfig(
            mode="api-only", ui_enabled=False, auth_enabled=True, admin_enabled=True,
            default_model="test", allowed_models=["test"], max_queue_size=0, concurrent_queries=1,
            query_timeout_seconds=60, max_body_bytes=65536, max_question_chars=8000,
            max_top_k=50, jobs_lifecycle="process_memory"))

    def test_server_job_receipt_and_result(self):
        jobs = JobManager(OperationGate(0))
        self.addCleanup(jobs.close)

        def fail():
            raise RuntimeError("private")

        index = IndexStatus(status="ready_loaded", ready=True, indexed_file_count=1,
                            index_revision="idx_test", needs_reindex=False)
        cases = [
            ("index_rebuild", ["index", "rebuild"], lambda: index.model_dump()),
            ("model_pull", ["models", "pull", "test"], lambda: {"model": "test"}),
            ("model_delete", ["models", "delete", "test"], fail),
        ]
        for kind, args, operation in cases:
            with self.subTest(kind=kind), patch.object(jobs.pool, "submit", side_effect=lambda run: run()):
                receipt = Job.model_validate(jobs.submit(kind, "test", operation))
                self.check_response(args, receipt, 202)
                result = Job.model_validate(jobs.get(receipt.job_id))
                self.assertEqual(result.status, "failed" if operation is fail else "succeeded")
                self.check_response(["jobs", "get", receipt.job_id], result)
