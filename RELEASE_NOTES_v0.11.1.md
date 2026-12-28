# LocalRAG 0.11.1

New Web and Server installations use **Gemma 4 12B QAT** for local answers.
For a less powerful PC, choose **Gemma 4 E4B QAT**. Qwen 4 remains available
on demand.

| Model | Ollama tag | Download |
| --- | --- | ---: |
| [Gemma 4 12B QAT](https://ollama.com/library/gemma4:12b-it-qat) | `gemma4:12b-it-qat` | 7.2 GB |
| [Gemma 4 E4B QAT](https://ollama.com/library/gemma4:e4b-it-qat) | `gemma4:e4b-it-qat` | 6.1 GB |
| [Qwen 4](https://ollama.com/library/qwen4:35b-a3b) | `qwen4:35b-a3b` | 37 GB |

These are model download sizes. Memory use also depends on the context length
and your hardware.

## Install or upgrade

Download **LocalRAG-v0.11.1.zip** for [Web and Server](https://github.com/Sergey360/LocalRAG/blob/v0.11.1/Readme.md#quick-start).
The optional **localrag-0.11.1-py3-none-any.whl** is the CLI for Python 3.10+.
Both downloads have SHA-256 files. Model weights are separate.

- **Web** downloads the selected local model at startup. To use the lighter
  model from the first start, set `LLM_MODEL=gemma4:e4b-it-qat` in `.env`
  before running Compose. You can also switch models later in Settings.
- **Server** now accepts `localrag server init --pc "D:\Documents\LocalRAG"`
  without `--model` for local answers. Use `--model` to choose another tag.
  An answer API still requires its own model ID. Install the selected local
  model in Ollama and include it in any explicit `LOCALRAG_ALLOWED_MODELS` list.
  See the [Server guide](https://github.com/Sergey360/LocalRAG/blob/v0.11.1/docs/server/linux-nas.ru.md#выбор-модели-ответов).
- **Upgrading from 0.11.0** preserves explicit choices. Keep your configuration,
  keys, Compose project and volumes. To retain the old default on an installation
  that relied on it implicitly, set `LLM_MODEL=qwen3.5:9b` in `.env` for Web
  or `.env.server` for Server before upgrading. Update any pinned `APP_VERSION`,
  `APP_RELEASE` or `LOCALRAG_IMAGE_TAG` values before rebuilding.

The default search model remains `intfloat/multilingual-e5-large`.
Changing only the answer model keeps the existing search index.
This release targets Docker Desktop on a PC. No comparative answer-quality
benchmark is claimed.
