"""Run the Web-v2 collector against one disposable, loopback-only Web index."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from localrag.runtime.web_eval_binding import assess_binding, canonical_sha256


def require(condition):
    if not condition:
        raise ValueError("Web acceptance evidence unavailable")


def model_digest(web, model):
    matches = [row for row in web.fetch_model_inventory() if row["name"] == model]
    require(len(matches) == 1)
    digest = str(matches[0].get("digest", "")).removeprefix("sha256:")
    require(re.fullmatch("[0-9a-f]{64}", digest))
    return digest


def inventory_for_build(core):
    """Measure each file in the read-only, flat PDF/TXT corpus once per build."""
    root = core.get_docs_path().resolve()
    files = {}
    for path in sorted(root.iterdir(), key=lambda p: p.name):
        require(path.is_file() and not path.is_symlink() and path.suffix.lower() in {".pdf", ".txt"})
        require(not any(c in path.name for c in "[]|"))
        with path.open("rb") as stream:
            files[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    require(files)
    return files


def effective_policy(core, model, top_k, policy):
    prompt_args = dict(answer_lang=policy.answer_language, role_prompt=policy.prompt, question="", context="")
    prompt = core.build_answer_prompt(**prompt_args)
    repair = core.build_repair_prompt(**prompt_args, draft_answer="")
    index = dict(core.get_embedding_index_metadata(), pdf_threshold=core.LOW_SIGNAL_PDF_QUALITY_THRESHOLD)
    return {
        "schema_version": "localrag.web-effective-policy.v1", "top_k": top_k,
        "role": policy.role, "role_style": policy.role_style, "answer_language": policy.answer_language,
        "prompt_sha256": hashlib.sha256(policy.prompt.encode()).hexdigest(),
        "generation_sha256": canonical_sha256({
            "request": core.build_ollama_generate_payload(model, prompt),
            "vector_min": core.MIN_VECTOR_CANDIDATES, "vector_max": core.MAX_VECTOR_CANDIDATES,
            "lexical_min": core.MIN_LEXICAL_TERM_LEN, "scan_limit": core.DOC_SCAN_LIMIT,
        }),
        "refinement_sha256": canonical_sha256(core.build_ollama_generate_payload(model, repair)),
        "index_build_sha256": canonical_sha256(index),
    }


class WebAcceptance:
    def __init__(self, web, core, *, image_sha256, model, top_k):
        require(web.server_settings.mode == "web" and not any(web.model_apis.values()))
        require(re.fullmatch("[0-9a-f]{40}", web.APP_RELEASE) and re.fullmatch("[0-9a-f]{64}", image_sha256))
        require(1 <= top_k <= min(50, web.server_settings.max_top_k))
        require((not core.INDEX_PATH.exists() or not any(core.INDEX_PATH.iterdir())) and core.get_default_model([]) == model)
        self.web, self.core = web, core
        self.service = web.server_runtime.service
        self.model, self.top_k = model, top_k
        digest = model_digest(web, model)
        self.files = inventory_for_build(core)
        inventory = [{"file": name, "sha256": value} for name, value in self.files.items()]
        core.rebuild_index()
        state = core.get_index_snapshot()
        require(state["status"] == "ready_ask" and state["index_revision"] and not state["needs_reindex"])
        self.store = core.vectordb
        require(core._sources_from_vectordb(self.store) ==
                {str((core.get_docs_path() / name).resolve()) for name in self.files})
        self.revision = state["index_revision"]
        settings = effective_policy(core, model, top_k, self.policy())
        metadata = dict(core.get_embedding_index_metadata(), index_revision=self.revision)
        provenance = {
            "candidate": web.APP_RELEASE, "build_sha256": image_sha256, "model": model, "model_sha256": digest,
            "corpus_sha256": canonical_sha256(inventory), "index_revision": self.revision,
            "index_build_sha256": settings["index_build_sha256"],
            "index_artifact_sha256": core._index_snapshot_sha256(core.INDEX_PATH, metadata),
        }
        self.expected = {"schema_version": "localrag.web-eval-expectation.v1", "provenance": provenance,
                         "policy": settings, "inventory": inventory}
        self.lineage = {"schema_version": "localrag.web-index-provenance.v1",
                        **{k: provenance[k] for k in ("index_revision", "corpus_sha256", "index_build_sha256",
                                                     "index_artifact_sha256")}}
        self.binding = {"schema_version": "localrag.web-runtime-binding.v1",
                        **{k: provenance[k] for k in ("candidate", "model", "model_sha256", "corpus_sha256",
                                                     "index_revision")}, "index_policy_sha256": canonical_sha256(settings)}
        self.binding_hash = canonical_sha256(self.binding)

    def policy(self):
        return self.service.policy(role="archivist", role_style="balanced", answer_language="ru", strict=True)

    def check_live(self, model, top_k, policy):
        state = self.core.get_index_snapshot()
        require(self.store is self.core.vectordb and state["index_revision"] == self.revision
                and state["ready"] and not state["needs_reindex"])
        require(model == self.model and top_k == self.top_k and self.web.APP_RELEASE == self.binding["candidate"])
        settings = effective_policy(self.core, model, top_k, policy)
        require(settings == self.expected["policy"])
        digest = model_digest(self.web, model)
        require(digest == self.binding["model_sha256"])
        return dict(self.expected, schema_version="localrag.web-eval-observation.v1", policy=settings,
                    provenance=dict(self.expected["provenance"], model_sha256=digest, index_revision=state["index_revision"]),
                    index_status=state["status"], needs_reindex=state["needs_reindex"], index_lineage=self.lineage)

    def meta(self):
        try:
            self.check_live(self.model, self.top_k, self.policy())
        except (ValueError, OSError):
            return Response(status_code=503)
        return JSONResponse(dict(self.web.get_app_meta(), web_eval_binding_sha256=self.binding_hash,
                                 index_revision=self.revision), headers={"Cache-Control": "no-store"})

    def query(self, question, model, top_k, policy, request_id):
        observed = self.check_live(model, top_k, policy)
        result = self.service.run(question, model, top_k, policy, request_id,
                                  require_structured=True, capture_evidence=True)
        snapshot, result._query_evidence = result._query_evidence, None
        require(snapshot is not None and snapshot.status == "captured" and snapshot.stage == "service"
                and snapshot.request_id == request_id and snapshot.index_revision == self.revision
                and snapshot.model == model and snapshot.requested_top_k == top_k)
        preview = result._display_context
        require(preview is not None and len(result.sources) == len(snapshot.chunks))
        records = []
        visible = []
        for source, chunk in zip(result.sources, snapshot.chunks):
            require(source.file == chunk.file and chunk.file in self.files and source.synthetic == chunk.synthetic_filename)
            require(chunk.source_sha256 in (None, self.files[chunk.file]))
            location = self.core._source_location_parts({
                "synthetic_source_header": source.synthetic, "page": source.page - 1 if source.page else None,
                "line_start": source.line_start, "line_end": source.line_end,
            })
            require(location and source.page == chunk.physical_page)
            if chunk.file.lower().endswith(".txt") and not chunk.synthetic_filename:
                require(chunk.line_range == (source.line_start, source.line_end))
            visible.append(("[" + " | ".join([chunk.file, *location]) + "]", chunk.text.strip()))
            records.append(dict(file=chunk.file, source_sha256=self.files[chunk.file], text=chunk.text,
                                synthetic_filename=chunk.synthetic_filename, physical_page=chunk.physical_page,
                                line_range=list(chunk.line_range) if chunk.line_range else None))
        retrieval = dict(schema_version="localrag.web-retrieval-observation.v1", request_id=request_id,
                         model=snapshot.model, index_revision=snapshot.index_revision, policy=observed["policy"],
                         question=question, answer=result.answer, records=records)
        checked = assess_binding(self.expected, observed, retrieval)
        require(checked["binding_sha256"] == self.binding_hash and checked["status"] == "available")
        complete = not preview.truncated and preview.blocks == tuple(visible)
        return result, {"X-LocalRAG-Web-Eval-Binding-SHA256": self.binding_hash,
                        "X-LocalRAG-Index-Revision": self.revision,
                        "X-LocalRAG-Evidence-Truncated": "false" if complete else "true"}


def create_app(web, acceptance, port):
    # Reuse the product handlers, without exposing file browsing or administration.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=web.lifespan)
    app.state.web_acceptance = acceptance
    app.middleware("http")(web.observability_middleware)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        if (not request.client or request.client.host != "127.0.0.1"
                or request.headers.get("host") != f"127.0.0.1:{port}" or "origin" in request.headers):
            return Response(status_code=403)
        return await call_next(request)

    app.get("/api/health")(web.api_health)
    app.get("/api/meta")(acceptance.meta)
    app.get("/api/models/data")(web.api_models_data)
    app.post("/api/ask")(web.api_ask)
    return app


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Exact installed default Ollama model")
    parser.add_argument("--image-sha256", required=True, help="Runtime image ID from Docker, without sha256:")
    parser.add_argument("--topk", type=int, default=6)
    parser.add_argument("--port", type=int, default=7862)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="localrag-web-") as directory:
        os.environ.update(INDEX_PATH=directory, LOCALRAG_SKIP_STARTUP="1", SKIP_INDEX_BOOTSTRAP="1",
                          HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
        import main as web
        import app as core
        import uvicorn

        acceptance = WebAcceptance(web, core, image_sha256=args.image_sha256, model=args.model, top_k=args.topk)
        # The operator compares this observation with the independent inputs.
        print(json.dumps(acceptance.binding, ensure_ascii=False, sort_keys=True), flush=True)
        uvicorn.run(create_app(web, acceptance, args.port), host="127.0.0.1", port=args.port,
                    proxy_headers=False, access_log=False)


if __name__ == "__main__":
    run()
