# LocalRAG 0.11.0

This release adds a shared document server and a command-line client. The
existing [Web app](https://github.com/Sergey360/LocalRAG/blob/v0.11.0/Readme.md#quick-start) still works on its own.

Download **LocalRAG-v0.11.0.zip** for the application. The optional
**localrag-0.11.0-py3-none-any.whl** is the HTTP client for Python 3.10+.
The downloads include SHA-256 files. Docker images and model weights are
downloaded separately on first use.

## Choose a way to ask

- In Web, choose a folder, a model and an answer language. Review the
  passages next to the answer, including PDF pages and text line numbers.
- For a shared folder on a PC, follow the [Docker Desktop guide](https://github.com/Sergey360/LocalRAG/blob/v0.11.0/docs/server/linux-nas.ru.md#пк-с-nvidia-и-docker-desktop).
  Install the client with Python 3.10 or later. Run `localrag server init --pc`
  with the folder and model on the server PC. Give readers only a query key.
  Keep the admin key private. Scripts can use `localrag ask --json` or
  [Server API v1](https://github.com/Sergey360/LocalRAG/blob/v0.11.0/docs/server/api-v1-contract.md).

## Models and documents

- For local answers, choose [Qwen 4](https://ollama.com/library/qwen4/tags)
  (`qwen4:35b-a3b`, 37 GB) or [Qwen 3.8](https://ollama.com/library/qwen3.8/tags)
  (`qwen3.8:27b`, 18–19 GB) on a workstation. These are download sizes.
  The smaller `qwen3.5:9b` remains the default for new installations.
  Set `LLM_MODEL=qwen4:35b-a3b` to make Qwen 4 your default. With Server,
  install the model in Ollama and include it in any explicit allowlist.
- Ollama and local embeddings remain the defaults. An [OpenAI-compatible API](https://github.com/Sergey360/LocalRAG/blob/v0.11.0/Readme.md#connect-model-apis)
  can handle answers, embeddings or both. Review the selected folder and
  destination before enabling it. An embedding service receives document
  text and names during indexing. An answer service receives the question
  and retrieved passages. The same applies to text recognized from scans.
- To [search scanned PDFs](https://github.com/Sergey360/LocalRAG/blob/v0.11.0/Readme.md#search-scanned-pdfs), set
  `LOCALRAG_PDF_OCR=1` and rebuild. Local recognition supports Russian and
  English. Check dates, names and numbers against the original page.

## Upgrading from 0.10.0

Keep your configuration, document folder and volumes. Back up the index and
settings before upgrading. Update any explicit `APP_VERSION`, `APP_RELEASE`
or `LOCALRAG_IMAGE_TAG` overrides. Changing the embedding provider or OCR
mode requires a new index.

Both Compose configurations use [Ollama 0.40.26](https://github.com/ollama/ollama/releases/tag/v0.40.26).
If your environment pins an older image, update `OLLAMA_TAG=0.40.26` for Qwen 4.
Existing local models, including Qwen 3.6, remain selectable.

The base Web configuration now works without an NVIDIA device. To keep
NVIDIA acceleration for Web, use the same Compose project with the GPU
override.

```sh
docker compose -f docker-compose.yml -f docker-compose.web.gpu.yml up -d --build
```

Web and Ollama now publish their existing ports on `127.0.0.1`. Open
[Web on this PC](http://127.0.0.1:7860) after updating. If you previously
used the PC's network address, use [Server with access keys](https://github.com/Sergey360/LocalRAG/blob/v0.11.0/docs/server/linux-nas.ru.md#удалённый-доступ-обновление-и-резервная-копия)
to share documents with other computers.

The first target is Docker Desktop on a PC. NAS compatibility is unverified.
The full 30-question comparison of Web and Server is pending.
