class ServiceError(Exception):
    """A public error with a safe, fixed message (never an upstream exception)."""

    def __init__(self, code: str, message: str, status: int, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable

    def detail(self, request_id: str) -> dict:
        return {"code": self.code, "message": self.message,
                "request_id": request_id, "retryable": self.retryable}


class AnswerProviderError(ServiceError):
    """Distinguish a catalogue or answer failure from a search failure in mixed setups."""

    def __init__(self, message: str):
        super().__init__("dependency_unavailable", message, 503, True)


class IndexNotReady(ServiceError):
    """Keep only public states from the snapshot that rejected the question."""

    def __init__(self, status: str | None = None):
        super().__init__("index_not_ready", "The document index is not ready.", 503, True)
        known = ("loading", "indexing", "no_documents", "build_failed", "saved_failed", "changes_detected")
        self.index_status = status if status in known else None
