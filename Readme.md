<div align="center">
<table border="0">
<tr>
<td width="140" valign="top">
  <img src="assets/LocalRAG-logo-s.png" width="112" alt="LocalRAG logo" style="border-radius: 10px;">
</td>
<td valign="middle">
  <h1>LocalRAG</h1>
  <p><strong>Local-first multilingual RAG for private document question answering</strong></p>
  <p>
    <a href="Readme.md">English</a> ·
    <a href="Readme.ru.md">Русский</a> ·
    <a href="Readme.nl.md">Nederlands</a> ·
    <a href="Readme.zh.md">中文</a> ·
    <a href="Readme.he.md">עברית</a>
  </p>
  <p>
    <a href="https://github.com/Sergey360/LocalRAG"><img src="https://img.shields.io/badge/GitHub-source-blue" alt="GitHub source"></a>
    <a href="https://ollama.com"><img src="https://img.shields.io/badge/Ollama-local%20LLM-black" alt="Ollama"></a>
  </p>
  <p>
    <img src="https://img.shields.io/badge/python-3.13-blue" alt="Python 3.13">
    <img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white" alt="FastAPI">
    <img src="https://img.shields.io/badge/FAISS-vector%20search-7B61FF" alt="FAISS">
    <img src="https://img.shields.io/badge/docker-compose-2496ED" alt="Docker Compose">
    <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
    <img src="https://img.shields.io/badge/UI-5%20languages-6A5ACD" alt="5 UI languages">
  </p>
</td>
</tr>
</table>
</div>

LocalRAG is a local Retrieval-Augmented Generation application for answering questions over private files on your own machine. It is an independent engineering project focused on local AI systems, multilingual UX, retrieval quality, explainability, and release discipline.

## Interface Preview

![LocalRAG home screen](assets/screenshots/localrag-home-en.png)

## Why This Project Exists

Most RAG demos look fine on a clean sample dataset and fall apart on real local folders: mixed formats, noisy OCR, multilingual content, inconsistent filenames, and weak source traceability. LocalRAG is my attempt to solve that more honestly.

The project is intentionally built around practical constraints:

- local document processing by default
- multilingual question answering
- explainable answers with source provenance
- retrieval that can survive OCR-heavy PDFs and mixed corpora
- release checks that measure answer quality, not only whether the server starts

## Tech Stack

### Backend and API

- `Python 3.13`
- `FastAPI`
- `Jinja2` server-rendered templates
- `HTMX` endpoints for partial UI refresh
- `vanilla JavaScript` for client behavior and settings state

### RAG Pipeline

- `Ollama` for local LLM inference
- `FAISS` for persistent vector search
- `intfloat/multilingual-e5-large` for embeddings
- `LangChain` splitters/loaders where appropriate
- custom hybrid retrieval, reranking, and source-priority heuristics
- provenance with file path, page number, and line ranges

### Product and UX Layer

- multilingual UI: `English`, `Russian`, `Dutch`, `Chinese`, `Hebrew`
- separate interface language and answer language
- built-in response roles: `Analyst`, `Engineer`, `Archivist`
- shared custom roles with their own prompt, language, model, style, and artwork
- in-app Ollama model manager and documents-folder picker

### Delivery and Quality

- `Docker Compose`
- `pytest`
- release smoke checks
- extended RAG eval runner with quality gate assertions
- `GitLab CI` for build and release checks during development
- `Kiwi TCMS` integration for structured test management

## Architecture Overview

```mermaid
flowchart LR
    A["Documents\nPDF DOCX TXT Markdown HTML Code"] --> B["Loaders and splitters"]
    B --> C["Embeddings\nlocal or API"]
    C --> D["FAISS index"]
    Q["User question"] --> E["Hybrid retrieval and reranking"]
    D --> E
    E --> F["Role-aware prompt builder"]
    F --> G["Ollama or answer API"]
    G --> H["Answer"]
    E --> I["Source provenance\nfile page lines"]
    I --> H
```

At a high level the flow is:

1. Load and normalize local files.
2. Split content into chunks and annotate metadata.
3. Build embeddings and persist a FAISS index.
4. Retrieve candidate chunks with hybrid scoring.
5. Apply role-aware prompting and answer-language rules.
6. Return the answer together with grounded source context.

## What I Implemented

The value of this project is not just the stack list. The interesting work is in the details.

- Built a multilingual local RAG application around FastAPI, Ollama, and FAISS.
- Added host-path to container-path mapping so the UI shows real system paths while Docker uses internal mounts.
- Implemented source provenance with file path, page references, and exact line ranges in the context panel.
- Added answer roles with editable master prompts and a shared server-side custom-role system.
- Added per-role defaults for answer language, model, style, and artwork.
- Built an Ollama model manager directly into the UI, including install, delete, and browser-default selection.
- Improved retrieval quality for OCR-heavy PDFs and title/cover queries using hybrid scoring and source-aware heuristics.
- Added a repeatable eval pipeline and a release quality gate instead of relying only on smoke tests.
- Integrated the workflow with Kiwi TCMS for formalized testing during development.

## Engineering Focus

This project reflects the engineering tradeoffs I care about:

- Files and the FAISS index stay with you. Connecting a model API shares data with the selected service.
- `Grounded answers`: provenance matters more than flashy generation.
- `Multilingual product thinking`: UI language and answer language are separate concerns.
- `Pragmatic release discipline`: tests, smoke, eval, and quality gates all matter.
- `Real-world retrieval quality`: mixed corpora and imperfect OCR are first-class constraints, not edge cases.

## Project Profile

The repository contains the local Web application and an HTTP server with a
thin command-line client. See the [Server API contract](docs/server/api-v1-contract.md)
and [Linux/NAS setup guide](docs/server/linux-nas.ru.md) for the server interface
and deployment options.

## Highlights

- Local Q&A over PDF, DOCX, TXT, Markdown, HTML, JSON, CSV, YAML, and source code files.
- Hybrid retrieval with source provenance, page references, and line ranges in the context panel.
- Separate interface language and answer language.
- Built-in answer roles: Analyst, Engineer, Archivist.
- Editable role prompts, role artwork, and server-side shared custom roles.
- Built-in Ollama model manager in the settings dialog.
- A 30-question benchmark for separate Server and Web evaluations. Both reviews are still open.

## Default Runtime for This Project

Defaults for a new installation:

- App version: `0.11.1`
- Default answer model: `gemma4:12b-it-qat`
- Embedding model: `intfloat/multilingual-e5-large`
- Windows host documents path: `C:\Temp\PDF`
- Container documents path: `/hostfs/c/Temp/PDF`
- App URL: `http://localhost:7860`
- API docs: `http://localhost:7860/docs`

New installations use [Gemma 4 12B QAT](https://ollama.com/library/gemma4:12b-it-qat) (7.2 GB download). For a less powerful PC, set `LLM_MODEL=gemma4:e4b-it-qat` in `.env` before starting Web. [Gemma 4 E4B QAT](https://ollama.com/library/gemma4:e4b-it-qat) is a 6.1 GB download. [Qwen 4](https://ollama.com/library/qwen4/tags) (37 GB) and [Qwen 3.8](https://ollama.com/library/qwen3.8/tags) (18–19 GB) remain optional. Existing installations keep their configured model.

To start Web with Qwen 4, set `LLM_MODEL=qwen4:35b-a3b` in `.env` before starting Compose. If you pinned Ollama, set `OLLAMA_TAG=0.40.26`. Web downloads the selected local model. You can also download Qwen 4 later under Models and set it as your default. For Server see the [PC guide](docs/server/linux-nas.ru.md#выбор-модели-ответов).

For a fresh Web install, set the document folder in the [Qwen 4 preset](.env.qwen4.example) and save it as `.env`. Keep your current settings when upgrading.

The embedding catalog includes `intfloat/multilingual-e5-large` (stable default), `BAAI/bge-m3`, `Alibaba-NLP/gte-multilingual-base`, `Qwen/Qwen3-Embedding-0.6B`, and optional `google/embeddinggemma-300m`. Changing the model or embedding adapter rebuilds the FAISS index; EmbeddingGemma also requires accepting its Hugging Face license.

## Quick Start

Setting up your own server? Follow the [Docker Desktop guide for NVIDIA PCs](docs/server/linux-nas.ru.md#пк-с-nvidia-и-docker-desktop) or the [Linux/NAS quick start](docs/server/linux-nas.ru.md#первый-запуск-на-cpu) in Russian. On a PC you can reuse your existing Ollama models and E5 cache.

Connecting to an existing [LocalRAG Server](docs/server/linux-nas.ru.md)? In a fresh Python 3.10+ environment, run these commands from the repository root. Replace the server URL and the path to your query key. Ask the operator which services process the documents and questions. For local Web, follow the instructions below.

```sh
python -m pip install .
localrag ask "When is the report due?" --language en --server https://rag.example.org --key-file ~/secrets/query.key
```

For repeat use, save the server address and key file path once with `localrag init --server https://rag.example.org --key-file ~/secrets/query.key`.

### Windows default flow

1. Install Docker Desktop.
2. Clone the repository:

   ```sh
   git clone https://github.com/Sergey360/LocalRAG.git
   cd LocalRAG
   ```

3. Review `.env.example` and create `.env` only if you need overrides.
4. Put your documents into `C:\Temp\PDF`.
5. Start LocalRAG Web. Search and answer generation run on the CPU by default. Memory requirements and speed depend on your models.

   ```sh
   docker compose up -d --build
   ```

   If Docker has access to an NVIDIA GPU, use the following command instead to accelerate both search and generation. Use it when upgrading to keep GPU acceleration.

   ```sh
   docker compose -f docker-compose.yml -f docker-compose.web.gpu.yml up -d --build
   ```

   To switch back to the CPU, run the first command in the same project directory. Keep the volumes so you can reuse your models.

6. You can also use the start scripts for CPU mode.

   ```powershell
   .\start_localrag.bat
   ```

   ```bash
   bash start_localrag.sh
   ```

   Development mode is explicit:

   ```powershell
   .\start_localrag.bat dev
   ```

   ```bash
   bash start_localrag.sh dev
   ```

7. Open the UI at `http://localhost:7860`.

Web runs without a password. Compose binds the Web and Ollama ports to `127.0.0.1` on this PC. To share documents with other computers, use [Server with access keys](docs/server/linux-nas.ru.md#удалённый-доступ-обновление-и-резервная-копия).

### Linux or non-default path

If you are not using the Windows default path, adjust these variables:

- `HOST_FS_ROOT`
- `HOST_FS_MOUNT`
- `DOCS_PATH`
- `HOST_DOCS_PATH`

The app displays the host path in the UI, while the container uses the mapped internal path.

## Configuration Reference

| Variable | Purpose | Default |
| --- | --- | --- |
| `APP_VERSION` | Application version shown in UI and API | `0.11.1` |
| `LLM_MODEL` | Default answer model | `gemma4:12b-it-qat` |
| `EMBED_MODEL` | Embedding model | `intfloat/multilingual-e5-large` |
| `HOST_FS_ROOT` | Host root mounted into the container | `C:/` |
| `HOST_FS_MOUNT` | Mount point inside the container | `/hostfs/c` |
| `DOCS_PATH` | Internal container documents path | `/hostfs/c/Temp/PDF` |
| `HOST_DOCS_PATH` | Host documents path shown in UI | `C:\Temp\PDF` |
| `OLLAMA_BASE_URL` | Ollama endpoint used by the app | `http://ollama:11434` |

## Search scanned PDFs

In Docker, set `LOCALRAG_PDF_OCR=1` in `.env` for Web or `.env.server` for Server. Rebuild with your usual Compose command and `--build`. LocalRAG reads Russian and English scans locally and cites the original PDF page. Changing this setting rebuilds the index. If you use an embedding API, the service also receives the recognized text during indexing.

## Connect model APIs

Web and Server support separate OpenAI-compatible endpoints for answers and embeddings. You can keep search on your PC and use a model on another machine for answers. Both roles run locally by default.

- For answers, set `LLM_MODEL`, `LOCALRAG_ANSWER_API_BASE_URL` and optionally `LOCALRAG_ANSWER_API_KEY`. The provider receives the question, instructions, retrieved passages and source names.
- For search, set `EMBED_MODEL`, `LOCALRAG_EMBEDDING_API_BASE_URL` and optionally `LOCALRAG_EMBEDDING_API_KEY`. Indexing can send document text and file names at startup. Search sends queries. Changing the embedding model or endpoint requires a new index.

Use `.env` for Web or `.env.server` for Server. Check the document folder first. Supply exact model IDs and a base URL such as `https://models.example.org/v1` for each enabled role. To offer multiple answer models, include the default and other IDs in `LOCALRAG_ALLOWED_MODELS`, separated by commas. Keep keys private. With API answers, run just the application using `docker compose up -d --build --no-deps localrag-app` for Web or `docker compose --env-file .env.server -f docker-compose.server.yml up -d --build --no-deps localrag` for Server. [API requirements](docs/server/api-v1-contract.md#optional-model-apis).

Web starts with `HOST_DOCS_PATH` for new API connections. Check this folder before restarting.

## Quality, Tests, and Release Gate

Run the local tests from the project root.

```sh
pytest -q
```

Check the benchmark files offline. This command sends no questions and loads no model.

```sh
python scripts/benchmark_contract.py --seed eval/benchmarks/rag_eval_extended.v3.json --manifest eval/benchmarks/rag_eval_extended.v3.manifest.json --preflight
```

Dataset 3.0.0 asks which edition of the 1987 primer was published. With the public files, expect exit code 1. Independent review is pending and the private source packet is excluded. Exit code 2 indicates an input error.

Use the [Server v2](docs/server/server-v1-evaluation.md) and [Web v2](docs/server/web-v2-evaluation.md) procedures separately for the same candidate. Each requires all 30 answers and an independent review of every claim. Web also requires evidence from the original retrieval. The optional CI job checks an existing Web report.

The [Web smoke test](RELEASE.md#release-smoke-checklist) sends one question to a running instance. Run it only on an approved test system with the expected model and document directory.

## API Endpoints

The endpoints below belong to local Web. Server clients use [API v1](docs/server/api-v1-contract.md).

- `GET /` — web interface
- `POST /api/ask` — ask a question
- `GET /api/status` — index status
- `GET /api/health` — liveness and readiness JSON
- `GET /api/meta` — version and runtime metadata
- `GET /metrics` — Prometheus text metrics for requests, RAG queries, index state, reindex jobs, and Ollama calls
- `GET /api/models` — installed model list
- `POST /api/reindex` — trigger reindex
- `GET /docs` — Swagger UI

## Project Files Worth Knowing

- `main.py` — FastAPI app and web endpoints
- `app/app.py` — retrieval, indexing, model calls, and runtime logic
- `web/` — templates, styles, and frontend logic
- `tests/` — API, retrieval, role, and eval-related tests
- `scripts/model_eval.py` — extended eval runner
- `scripts/assert_eval_gate.py` — release quality threshold checker
- `RELEASE.md` — release checklist and packaging notes

## License

MIT

## Maintainer

Sergey360

- GitHub: <https://github.com/Sergey360/LocalRAG>
