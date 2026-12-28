import asyncio
import time
import threading

from localrag.domain.errors import AnswerProviderError, IndexNotReady, ServiceError
from localrag.runtime.execution import OperationGate, QueryExecutor
from localrag.runtime.jobs import JobManager, current_job_id
from localrag.services.query import QueryService


class ServerRuntime:
    def __init__(self, settings, provider):
        self.settings = settings
        self.provider = provider
        self.model_key = provider.model_backend.model_key
        self.service = QueryService(provider)
        self.gate = OperationGate(settings.max_queue_size)
        self.executor = QueryExecutor(self.gate)
        self.jobs = self._new_jobs()
        self.config_lock = threading.Lock()
        self.default_model = settings.default_model
        self.allowed_models = list(settings.allowed_models)
        self.inventory_lock = threading.Lock()
        self.inventory = []
        self.inventory_updated_at = 0.0
        self._inventory_started = 0
        self._inventory_published = 0
        self.startup_done = False
        self.background = []
        self.stopping = False
        self.closed = False
        self.stop_monitor = None

    def _new_jobs(self):
        return JobManager(self.gate, on_complete=getattr(self.provider, "record_admin_job", None))

    def configuration(self):
        with self.config_lock:
            return {
                "mode": self.settings.mode, "ui_enabled": self.settings.ui_enabled,
                "auth_enabled": self.settings.auth_enabled, "admin_enabled": self.settings.admin_enabled,
                "default_model": self.default_model, "allowed_models": list(self.allowed_models),
                "max_queue_size": self.settings.max_queue_size, "concurrent_queries": 1,
                "query_timeout_seconds": self.settings.query_timeout_seconds,
                "max_body_bytes": self.settings.max_body_bytes,
                "max_question_chars": self.settings.max_question_chars,
                "max_top_k": self.settings.max_top_k, "jobs_lifecycle": "process_memory",
            }

    def configure(self, patch):
        with self.gate.administration(), self.config_lock:
            default = patch.default_model or self.default_model
            allowed = patch.allowed_models if patch.allowed_models is not None else self.allowed_models
            if default not in allowed:
                raise ServiceError("validation_error", "Default model must be allowed.", 422)
            self.default_model, self.allowed_models = default, list(allowed)
        return self.configuration()

    def index(self):
        return self.provider.get_index_snapshot()

    def refresh_inventory(self):
        # The monitor and foreground requests may overlap. Order samples by
        # start, but never block readiness on the provider or an unfinished poll.
        with self.inventory_lock:
            self._inventory_started += 1
            sample = self._inventory_started
        try:
            names = list(self.provider.get_ollama_models())
        except Exception:
            names = None
        with self.inventory_lock:
            if sample > self._inventory_published:
                self._inventory_published = sample
                self.inventory = names.copy() if names is not None else []
                self.inventory_updated_at = time.monotonic()
        if names is None:
            raise AnswerProviderError("Model inventory is unavailable.")
        return names

    def has_model(self, names, model):
        key = self.model_key(model)
        return any(self.model_key(name) == key for name in names)

    def permitted_inventory(self, names, allowed):
        # Preserve provider order for fallback selection, but expose only
        # configured spellings. Authorization still compares exact strings.
        aliases = {}
        for name in allowed:
            aliases.setdefault(self.model_key(name), []).append(name)
        return list(dict.fromkeys(
            alias for name in names for alias in aliases.get(self.model_key(name), ())
        ))

    def ready(self):
        if not self.startup_done or self.stopping:
            return False
        with self.inventory_lock:
            available = list(self.inventory)
            fresh = time.monotonic() - self.inventory_updated_at < 60
        with self.config_lock:
            default = self.default_model
        return fresh and self.has_model(available, default) and self.index()["ready"]

    async def query(self, payload, request_id, *, ui_language="en"):
        top_k = payload.top_k
        if "top_k" not in payload.model_fields_set:
            top_k = min(top_k, self.settings.max_top_k)
        if len(payload.question) > self.settings.max_question_chars or top_k > self.settings.max_top_k:
            raise ServiceError("validation_error", "Query exceeds the configured limits.", 422)
        if not self.startup_done or self.stopping:
            raise IndexNotReady(None if self.stopping else "loading")
        started = time.perf_counter()

        def execute():
            try:
                # Read effective policy only after admission has excluded admin
                # changes; do file/model work on the inference thread.
                with self.config_lock:
                    default, allowed = self.default_model, list(self.allowed_models)
                if payload.model and payload.model not in allowed:
                    raise ServiceError("model_forbidden", "Requested model is not allowed.", 403)
                policy = self.service.policy(role=payload.role, role_style=payload.role_style,
                                             answer_language=payload.answer_language,
                                             ui_language=ui_language, strict=True)
                index = self.index()
                if not index["ready"]:
                    raise IndexNotReady(index.get("status"))
                available = self.permitted_inventory(self.refresh_inventory(), allowed)
                model = self.service.model(payload.model, available, policy, allowed=allowed,
                                           default=default, strict=True)
                result = self.service.run(payload.question, model, top_k, policy, request_id,
                                          include_sources=payload.include_sources, require_structured=True)
                return result.model_copy(update={"duration_ms": int((time.perf_counter() - started) * 1000)})
            except ServiceError:
                raise
            except Exception:
                raise ServiceError("internal_error", "The query failed.", 500) from None

        return await self.executor.run(execute, self.settings.query_timeout_seconds)

    def rebuild(self):
        self.provider.run_reindex_job(trigger="api_v1", job_id=current_job_id.get())
        result = self.index()
        if result["status"] in {"build_failed", "saved_failed"}:
            raise ServiceError("operation_failed", "Index rebuild failed.", 503, True)
        return result

    def pull(self, model):
        # Run the synchronous worker in the managed job, never start a second
        # legacy thread whose completion would release the operation gate early.
        if not self.provider._pull_model_worker(
            model, self.provider.get_current_correlation_id(),
            confirm=lambda: self._confirm_model_change(model, installed=True),
        ):
            raise ServiceError("dependency_unavailable", "Model pull failed.", 503, True)
        return {"model": model}

    def delete(self, model):
        if not self.provider.delete_ollama_model(model).get("ok"):
            raise ServiceError("dependency_unavailable", "Model deletion failed.", 503, True)
        return self._confirm_model_change(model, installed=False)

    def _confirm_model_change(self, model, *, installed):
        # A write might already have taken effect. Never advise a blind retry.
        try:
            confirmed = self.has_model(self.refresh_inventory(), model) == installed
        except ServiceError:
            confirmed = False
        if not confirmed:
            raise ServiceError("dependency_unavailable", "Model change unconfirmed. Check inventory.", 503)
        return {"model": model}

    def start_delete(self, model, request_id):
        # Guard default/embedding at admission, then recheck after acquiring
        # the job gate to cover a concurrent configuration update.
        def operation():
            self.check_deletable(model)
            return self.delete(model)
        self.check_deletable(model)
        return self.jobs.submit("model_delete", request_id, operation)

    def check_deletable(self, model):
        with self.config_lock:
            protected = {self.default_model, self.provider.get_embedding_model_name()}
        if self.has_model(protected - {None, ""}, model):
            raise ServiceError("operation_conflict", "The active model cannot be deleted.", 409)

    async def start(self, skip=False):
        self.startup_done = False
        self.stopping = False
        # A cancelled /models caller can leave its synchronous lookup running.
        # Keep the sequence monotonic so it cannot republish into this lifespan.
        with self.inventory_lock:
            self.inventory = []
            self.inventory_updated_at = 0.0
            self._inventory_published = self._inventory_started
        if self.closed:
            self.gate = OperationGate(self.settings.max_queue_size)
            self.executor = QueryExecutor(self.gate)
            self.jobs = self._new_jobs()
            self.background = []
            self.closed = False
        self.stop_monitor = asyncio.Event()
        if skip:
            self.startup_done = True
        else:
            self.gate.admit_admin()

            async def bootstrap():
                try:
                    await asyncio.to_thread(self.provider.ensure_index_ready_on_startup)
                except Exception:
                    # Safe health response remains not_ready; no traceback data
                    # from document loaders is exposed over HTTP.
                    self.provider.logging.error("Index startup failed")
                finally:
                    self.startup_done = True
                    self.gate.release_admin()

            self.background.append(asyncio.create_task(bootstrap()))

        async def monitor():
            while not self.stop_monitor.is_set():
                try:
                    await asyncio.to_thread(self.refresh_inventory)
                except ServiceError:
                    # refresh_inventory already applied the failure in sample order.
                    pass
                try:
                    await asyncio.wait_for(self.stop_monitor.wait(), timeout=15)
                except asyncio.TimeoutError:
                    pass

        self.background.append(asyncio.create_task(monitor()))

    async def close(self):
        self.stopping = True
        if self.stop_monitor is not None:
            self.stop_monitor.set()
        # Drain the bootstrap and monitor, including their synchronous work.
        if self.background:
            await asyncio.gather(*self.background, return_exceptions=True)
        # Do not let another lifespan open fresh inference/admin slots while
        # synchronous calls from the old lifespan still own model/index state.
        await asyncio.to_thread(self.executor.pool.shutdown, wait=True, cancel_futures=True)
        await asyncio.to_thread(self.jobs.pool.shutdown, wait=True)
        self.startup_done = False
        self.closed = True
