"""Minimal ASGI lifecycle fixture: no backend, models, keys or payload logging."""
import asyncio
import json
import logging
import os
from pathlib import Path
import signal
import sys
import time


EVENTS = Path(os.environ["LOCALRAG_LAUNCHER_PROBE_EVENTS"])


def record(name):
    with EVENTS.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": name, "pid": os.getpid(), "at": time.monotonic()}) + "\n")


class ShutdownObserver(logging.Handler):
    """Observe Uvicorn's shutdown without replacing its signal handlers."""

    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()

    def emit(self, message):
        if (message.name == "uvicorn.error" and message.levelno == logging.INFO
                and message.getMessage() == "Shutting down" and not self.started.is_set()):
            record("shutdown_started")
            self.started.set()


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                record("startup")
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                record("shutdown_complete")
                await send({"type": "lifespan.shutdown.complete"})
                return
    elif scope["type"] == "http":
        if scope["path"] == "/hold":
            # Uvicorn 0.41 logs this on the event loop before draining HTTP.
            # A fixed sleep could finish before the host ever requested a stop.
            logger = logging.getLogger("uvicorn.error")
            observer = ShutdownObserver()
            logger.addHandler(observer)
            try:
                record("request_started")
                await asyncio.wait_for(observer.started.wait(), timeout=8)
                record("request_finished")
            finally:
                logger.removeHandler(observer)
                observer.close()
        if scope["path"] == "/signal":
            # Exercise real Uvicorn's installed Python SIGINT handler. This is
            # not a Windows OS console-control/TerminateProcess event.
            asyncio.get_running_loop().call_later(0.1, signal.raise_signal, signal.SIGINT)
        import uvicorn
        payload = {"status": "ready" if scope["path"] == "/health/ready" else "live",
                   "pid": os.getpid(), "uid": os.geteuid() if hasattr(os, "geteuid") else None,
                   "uvicorn_version": uvicorn.__version__,
                   "ml_loaded": any(name in sys.modules for name in ("torch", "faiss", "gradio", "sentence_transformers"))}
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(payload).encode()})
