import asyncio
import json

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer
from starlette.exceptions import HTTPException

from localrag.domain.errors import IndexNotReady, ServiceError
from localrag.domain.models import (AnswerResult, ConfigPatch, ErrorResponse, IndexStatus,
                                   Job, ModelList, ModelOperation, QueryRequest, RoleList, SafeConfig)


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Repeated JSON field")
    return fields


class _V1Request(Request):
    async def json(self):
        body = await self.body()
        try:
            return json.loads(body, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            # FastAPI recognizes JSONDecodeError as a body validation failure.
            # Never include the raw document or a field name in diagnostics.
            raise json.JSONDecodeError("Invalid JSON body", "", 0) from None


class _V1Route(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        if self.methods.isdisjoint({"POST", "PATCH"}):
            return handler

        async def handle(request: Request):
            # FastAPI chooses the media type and validates the typed payload.
            # A schema validator would see only the last value of a repeated key.
            return await handler(_V1Request(request.scope, request.receive))

        return handle


def error_response(error, request_id):
    headers = {"X-Request-ID": request_id}
    if error.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if error.status == 429:
        headers["Retry-After"] = "1"
    if isinstance(error, IndexNotReady) and error.index_status:
        headers["X-LocalRAG-Index-Status"] = error.index_status
    return JSONResponse({"error": error.detail(request_id)}, status_code=error.status, headers=headers)


def install_api(app, runtime):
    # Auth enforcement lives before dispatch in ServerBoundary. This dependency
    # describes the same Bearer interface to enabled OpenAPI/Swagger clients.
    router = APIRouter(prefix="/api/v1", route_class=_V1Route, dependencies=[Depends(HTTPBearer(auto_error=False))],
                       responses={status: {"model": ErrorResponse} for status in
                                  (400, 401, 403, 404, 409, 413, 422, 429, 500, 503, 504)})

    def request_id(request):
        return request.state.request_id

    @app.exception_handler(ServiceError)
    async def handle_service_error(request: Request, exc: ServiceError):
        return error_response(exc, request_id(request))

    @app.exception_handler(RequestValidationError)
    async def handle_validation(request: Request, exc):
        # Pydantic errors include input values; never reflect raw question/key.
        return error_response(ServiceError("validation_error", "Request validation failed.", 422), request_id(request))

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, exc):
        code = {404: "not_found", 405: "method_not_allowed", 400: "invalid_request"}.get(exc.status_code, "invalid_request")
        return error_response(ServiceError(code, "The request could not be handled.", exc.status_code), request_id(request))

    @router.post("/query", response_model=AnswerResult)
    async def query(payload: QueryRequest, request: Request):
        result = await runtime.query(payload, request_id(request))
        return result

    @router.get("/index", response_model=IndexStatus)
    async def index_status():
        return runtime.index()

    def model_changes_enabled():
        return runtime.settings.admin_enabled and runtime.settings.model_changes_enabled

    def require_model_changes():
        if not model_changes_enabled():
            raise ServiceError("model_changes_disabled", "Model changes are disabled on this server.", 403)

    @router.get("/models", response_model=ModelList, response_model_exclude_defaults=True)
    async def models():
        available = await asyncio.to_thread(runtime.refresh_inventory)
        config = runtime.configuration()
        installed = set(runtime.permitted_inventory(available, config["allowed_models"]))
        return {"default_model": config["default_model"], "model_changes_enabled": model_changes_enabled(), "models": [
            {"name": name, "available": name in installed} for name in config["allowed_models"]]}

    @router.get("/roles", response_model=RoleList)
    async def roles():
        p = runtime.provider
        custom = await asyncio.to_thread(p.get_server_custom_roles)
        translate = lambda key: p.translate(key, "en")
        builtins = [{"id": key, "name": translate(value["label_key"]), "custom": False}
                    for key, value in p.ROLE_PRESETS.items()]
        return {"default_role": p.DEFAULT_ROLE, "roles": builtins + [
            {"id": role["id"], "name": role["name"], "custom": True} for role in custom],
            "styles": list(p.ROLE_STYLE_PRESETS), "languages": list(p.LANGS)}

    @router.get("/admin/config", response_model=SafeConfig)
    async def configuration():
        return runtime.configuration()

    @router.patch("/admin/config", response_model=SafeConfig)
    async def configure(payload: ConfigPatch):
        return runtime.configure(payload)

    @router.post("/index/rebuild", status_code=202, response_model=Job)
    async def rebuild(request: Request):
        body = await request.body()
        if body:
            try:
                value = await request.json()
            except ValueError:
                value = None
            if value != {}:
                raise ServiceError("validation_error", "Rebuild accepts only an empty object.", 422)
        return runtime.jobs.submit("index_rebuild", request_id(request), runtime.rebuild)

    @router.get("/jobs/{job_id}", response_model=Job)
    async def job(job_id: str):
        return runtime.jobs.get(job_id)

    @router.post("/admin/models/pull", status_code=202, response_model=Job)
    async def pull(payload: ModelOperation, request: Request):
        require_model_changes()
        return runtime.jobs.submit("model_pull", request_id(request), lambda: runtime.pull(payload.model))

    @router.delete("/admin/models/{model:path}", status_code=202, response_model=Job)
    async def delete(model: str, request: Request):
        try:
            value = ModelOperation(model=model)
        except ValueError:
            raise ServiceError("validation_error", "Invalid model name.", 422) from None
        require_model_changes()
        return runtime.start_delete(value.model, request_id(request))

    @app.get("/health/live")
    async def live():
        return {"status": "live"}

    @app.get("/health/ready")
    async def ready():
        available = runtime.ready()
        return JSONResponse({"status": "ready" if available else "not_ready"},
                            status_code=200 if available else 503)

    app.include_router(router)
