"""Real ASGI app with deterministic embeddings/inference, only for disposable QA.

No API/service/retrieval/auth implementation is substituted. Control files are
local test synchronization, never exposed as HTTP routes or shipped in images.
"""
import argparse
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time


def fixture_answer(context):
    """Only echo a complete policy line from one of the two test corpora."""
    policies = {
        "The fixture operator stores backups in the Cedar vault.",
        "The fixture operator stores backups in the Maple vault.",
    }
    matches = policies.intersection(context.splitlines())
    if len(matches) != 1:
        raise AssertionError("Expected one unambiguous backup policy in retrieved text")
    return matches.pop()


def fixture_inventory(state, event, correlation_id):
    down = (state / "dependency-down").exists()
    # HTTP calls inherit the correlation context via to_thread/copy_context.
    # Only record origin and availability, never credentials or model names.
    origin = "request" if correlation_id else "monitor"
    event(f"inventory_{origin}_{'offline' if down else 'online'}")
    if down:
        raise RuntimeError("Fixture model catalogue offline")
    return json.loads((state / "inventory.json").read_text(encoding="utf-8"))


def observe_lifespan(app, event):
    async def observed(scope, receive, send):
        if scope["type"] != "lifespan":
            return await app(scope, receive, send)

        async def receive_event():
            message = await receive()
            if message["type"] == "lifespan.shutdown":
                event("shutdown_started")
            return message

        async def send_event(message):
            await send(message)
            if message["type"] == "lifespan.shutdown.complete":
                event("shutdown_complete")

        await app(scope, receive_event, send_event)

    return observed


def fixture_controls(state, get_request_id):
    event_lock = threading.Lock()

    def event(name, *, model_name=None):
        row = {"event": name, "pid": os.getpid()}
        if name == "query_started":
            # Only the two disposable fixture identities may be distinguished.
            row["fixture_model"] = {
                "fixture/qa-model:latest": "primary", "fixture/second:latest": "second",
            }.get(model_name, "other")
        if name in {"retrieval_started", "query_started", "query_finished", "model_started", "rebuild_started"}:
            request_id = get_request_id()
            if re.fullmatch(r"contract-[0-9a-f]{32}", request_id):
                row["request_id"] = request_id
        with event_lock:
            row["at"] = time.monotonic()
            with (state / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(row) + "\n")

    def hold(name, *, model_name=None):
        event(name + "_started", model_name=model_name)
        deadline = time.monotonic() + 45
        while (state / ("hold-" + name)).exists():
            if time.monotonic() > deadline:
                raise RuntimeError("Fixture synchronization deadline")
            time.sleep(0.02)

    return event, hold


def fixture_model_operations(state, event, hold, get_request_id):
    # The inventory monitor may read concurrently with a job.
    lock = threading.Lock()

    def inventory():
        with lock:
            return fixture_inventory(state, event, get_request_id())

    def change(model, headers, *, install):
        assert headers and headers.get("X-Request-ID") == get_request_id()
        hold("model")
        with lock:
            names = fixture_inventory(state, event, get_request_id())
            if install and model not in names:
                names.append(model)
            if not install:
                names = [name for name in names if name != model]
            (state / "inventory.json").write_text(json.dumps(names), encoding="utf-8")

    def pull(model, headers=None):
        change(model, headers, install=True)
        return ()

    def delete(model, headers=None):
        change(model, headers, install=False)

    return inventory, pull, delete


def fixture_workers(state, event, hold, original_build):
    def chat(context, question, model_name, role_prompt=None):
        try:
            hold("query", model_name=model_name)
            if "EXTERNAL_SOURCE_CANARY" in context:
                raise AssertionError("Outside corpus entered generation")
            if (state / "fail-query").exists():
                raise RuntimeError("PRIVATE_BACKEND_CANARY /private/server/internal")
            return fixture_answer(context)
        finally:
            event("query_finished")

    def build():
        hold("rebuild")
        if (state / "fail-rebuild").exists():
            raise RuntimeError("PRIVATE_BUILD_CANARY /private/server/index")
        return original_build()

    return chat, build


def observe_index_access(event, embeddings, load_index):
    def get_embeddings():
        event("embeddings_requested")
        return embeddings()

    def load(*args, **kwargs):
        event("index_load")
        return load_index(*args, **kwargs)

    return get_embeddings, load


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True)
    parser.add_argument("--port", required=True, type=int)
    args = parser.parse_args()
    state = Path(args.state).resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import main
    import uvicorn
    from langchain_core.embeddings import Embeddings

    core = sys.modules["app"]
    # Uvicorn's stdout/stderr capture need not include application events.
    # Preserve the real JSON formatter's output in the disposable state.
    main.STRUCTURED_LOGGER.setLevel(logging.INFO)
    main.STRUCTURED_LOGGER.addHandler(logging.FileHandler(state / "structured.jsonl", encoding="utf-8"))
    event, hold = fixture_controls(state, main.get_current_correlation_id)

    class FixtureEmbeddings(Embeddings):
        def embed_documents(self, texts):
            if any("EXTERNAL_SOURCE_CANARY" in text for text in texts):
                raise AssertionError("Outside corpus entered document embeddings")
            if (state / "hold-embedding").exists():
                if "Temporary backup supplement." not in texts:
                    raise AssertionError("Temporary source did not reach embedding")
                hold("embedding")
            return [self.embed_query(text) for text in texts]

        def embed_query(self, text):
            # Deterministic vector; actual FAISS persistence and hybrid ranker.
            return [float(len(text) % 17 + 1), float(text.lower().count("vault") + 1), 1.0]

    core.get_embeddings, load_index = observe_index_access(event, FixtureEmbeddings, core.FAISS.load_local)
    core.FAISS.load_local = staticmethod(load_index)
    main.SERVER_PROFILE_FILE = state / "profile.json"

    inventory, pull, delete = fixture_model_operations(state, event, hold, main.get_current_correlation_id)
    main.get_ollama_models = inventory
    core.get_ollama_models = inventory
    main.model_backend.pull = pull
    main.model_backend.delete = delete

    retrieve = core.retrieve_relevant_docs_with_debug

    def observe_retrieval(*args, **kwargs):
        event("retrieval_started")
        return retrieve(*args, **kwargs)

    core.retrieve_relevant_docs_with_debug = observe_retrieval

    core.ollama_chat, core.build_vectorstore = fixture_workers(state, event, hold, core.build_vectorstore)

    # Inject after the filesystem scan, before the real indexer splits documents.
    if os.environ.get("LOCALRAG_QA_POISON") == "1":
        original_load = core.load_documents

        def load(*, scanned_sources=None):
            from langchain_core.documents import Document
            event("external_sources_injected")
            documents = original_load(scanned_sources=scanned_sources)
            return documents + [Document(page_content="EXTERNAL_SOURCE_CANARY Cedar vault",
                                         metadata={"source": source}) for source in
                                (str(state / "outside.txt"), "../outside.txt", "C:/private/outside.txt", "\\\\private-server\\share\\outside.txt")]
        core.load_documents = load

    async def check_stop():
        # Windows terminate() bypasses ASGI shutdown. This marker is local to
        # the disposable fixture and never exposed through the application.
        if (state / "stop-server").exists():
            server.should_exit = True

    server = uvicorn.Server(uvicorn.Config(
        observe_lifespan(main.app, event), host="127.0.0.1", port=args.port,
        access_log=True, log_level="info", lifespan="on", workers=1,
        callback_notify=check_stop if os.name == "nt" else None, timeout_notify=0,
    ))
    server.run()


if __name__ == "__main__":
    run()
