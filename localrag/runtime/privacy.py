"""Keep private request data out of HTTP diagnostics."""
import hashlib
import logging
from contextvars import ContextVar


# Uvicorn emits its access record while sending http.response.start. A response
# outside the application boundary has no trusted route information.
access_route = ContextVar("access_route", default="unmatched")


def request_id_contains_bearer(request_id, authorization):
    """Check only the supplied credentials, regardless of their validity."""
    # Match the authorization parser for an opaque single token. A proxy
    # may also have combined multiple headers into one malformed field.
    fields = [authorization] if len(authorization.split()) == 2 else authorization.split(",")
    for field in fields:
        parts = field.split()
        if len(parts) < 2 or parts[0].lower() != "bearer":
            continue
        token = parts[1]
        if token in request_id:
            return True
        if len(request_id) >= 64 and hashlib.sha256(token.encode()).hexdigest() in request_id.lower():
            return True
    return False


def route_template(scope):
    return getattr(scope.get("route"), "path", None) or "unmatched"


def safe_http_method(method):
    if method in {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE", "TRACE", "CONNECT"}:
        return method
    return "OTHER"


class PrivateAccessLogFilter(logging.Filter):
    def filter(self, record):
        # Never pass an unrecognized access record through unsanitized.
        if not isinstance(record.args, tuple) or len(record.args) != 5:
            return False
        client, method, _, version, status = record.args
        record.args = (client, safe_http_method(method), access_route.get(), version, status)
        return True


def protect_access_logs():
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, PrivateAccessLogFilter) for item in logger.filters):
        logger.addFilter(PrivateAccessLogFilter())
