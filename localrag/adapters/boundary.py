import logging
import time

from localrag.adapters.http_api_v1 import error_response
from localrag.domain.errors import ServiceError
from localrag.runtime.privacy import access_route, request_id_contains_bearer, route_template


class ServerBoundary:
    """Auth before dispatch and bounded body before parser allocation.

    Pure ASGI middleware also checks chunked/lying Content-Length bodies.
    """

    def __init__(self, app, settings, keys, normalize_request_id, *, on_rejection=None):
        self.app = app
        self.settings = settings
        self.keys = keys
        self.normalize_request_id = normalize_request_id
        self.on_rejection = on_rejection

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            # This server has no websocket interface; don't expose future mounts
            # through an HTTP-only auth boundary.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        raw_headers = [(key.lower(), value) for key, value in scope.get("headers", [])]
        headers = dict(raw_headers)
        credentials = [value.decode("latin1") for key, value in raw_headers if key == b"authorization"]
        request_id = self.normalize_request_id(headers.get(b"x-request-id", b"").decode("latin1"))
        # Also cover public requests and rejected or retired keys. Never look
        # up a trace ID in the key store or retain the original in job state.
        if b"x-request-id" in headers and any(request_id_contains_bearer(request_id, v) for v in credentials):
            request_id = self.normalize_request_id(None)
        scope.setdefault("state", {})["request_id"] = request_id
        # Keep the observability context and the public response id identical.
        scope["headers"] = [(key, value) for key, value in raw_headers
                            if key != b"x-request-id"] + [(b"x-request-id", request_id.encode("ascii"))]
        path = scope["path"]
        public = scope["method"] == "GET" and path in {"/health/live", "/health/ready"}
        versioned = path == "/api/v1" or path.startswith("/api/v1/")
        administrative = path.startswith(("/api/v1/admin/", "/api/v1/jobs/")) or path == "/api/v1/index/rebuild"
        server = self.settings.mode != "web"
        required = "admin" if administrative or (server and not versioned and path != "/api/ask") else "query"
        docs = path in {"/docs", "/openapi.json", "/redoc"} or path.startswith("/docs/")
        metrics = path == "/metrics"
        if docs or metrics:
            required = "admin"
        pre_dispatch = True

        async def send_with_id(message):
            if message["type"] != "http.response.start":
                await send(message)
                return
            # Health and v1 results, including access errors, describe one
            # exchange. Preserve unrelated cache policies on UI/static routes.
            replaced = {b"x-request-id": request_id.encode("ascii")}
            if public or versioned:
                replaced[b"cache-control"] = b"no-store"
            message["headers"] = [(key, value) for key, value in message.get("headers", [])
                                  if key.lower() not in replaced] + list(replaced.items())
            token = access_route.set("pre_dispatch" if pre_dispatch else route_template(scope))
            try:
                await send(message)
            finally:
                access_route.reset(token)

        try:
            if not public and self.settings.auth_enabled:
                # Never let header order decide which identity grants access.
                authorization = credentials[0] if len(credentials) == 1 else None
                scope["state"]["auth_role"] = self.keys.authorize(authorization, required)
            if not public and required == "admin" and not self.settings.admin_enabled:
                raise ServiceError("forbidden", "Administrative access is disabled.", 403)
            if (docs and not self.settings.docs_enabled) or (metrics and not self.settings.metrics_enabled):
                raise ServiceError("not_found", "Resource was not found.", 404)
            if server and not public and not versioned and not docs and not metrics:
                # Route shutdown avoids bypassing queue/jobs/corpus policies even
                # with a valid admin key. web mode keeps the local interfaces.
                allowed_ui = {"/", "/api/ask", "/api/lang", "/api/lang_switch"}
                allowed_ui_route = path in allowed_ui or path.startswith(("/static/", "/app-static/"))
                if not self.settings.ui_enabled or not allowed_ui_route:
                    raise ServiceError("not_found", "Resource was not found.", 404)
            if scope["method"] not in {"GET", "HEAD", "OPTIONS"}:
                raw_length = headers.get(b"content-length")
                try:
                    declared = int(raw_length) if raw_length is not None else 0
                except ValueError:
                    raise ServiceError("invalid_request", "Invalid content length.", 400) from None
                if declared < 0:
                    raise ServiceError("invalid_request", "Invalid content length.", 400)
                if declared > self.settings.max_body_bytes:
                    raise ServiceError("body_too_large", "Request body exceeds the limit.", 413)
                body, size = [], 0
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    size += len(chunk)
                    if size > self.settings.max_body_bytes:
                        raise ServiceError("body_too_large", "Request body exceeds the limit.", 413)
                    body.append(chunk)
                    if not message.get("more_body", False):
                        break
                used = False

                async def replay():
                    nonlocal used
                    if not used:
                        used = True
                        return {"type": "http.request", "body": b"".join(body), "more_body": False}
                    return await receive()

                bounded_receive = replay
            else:
                bounded_receive = receive
        except ServiceError as error:
            # The normal HTTP observer runs inside this boundary. Do not
            # dispatch the request or forward its path, credentials or body.
            if self.on_rejection is not None:
                try:
                    self.on_rejection(
                        correlation_id=request_id, status_code=error.status,
                        duration_seconds=time.perf_counter() - started,
                        method=scope["method"], route="pre_dispatch",
                        client_host=scope["client"][0] if scope.get("client") else "",
                        user_agent=headers.get(b"user-agent", b"").decode("latin1"),
                    )
                except Exception:
                    logging.error("Failed to record rejected HTTP request")
            await error_response(error, request_id)(scope, receive, send_with_id)
            return

        pre_dispatch = False
        await self.app(scope, bounded_receive, send_with_id)
