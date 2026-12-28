# LocalRAG Release Notes

## Target version

`0.11.1`

[What's new and how to upgrade](RELEASE_NOTES_v0.11.1.md)

## Desktop release

### Changes for users

- Web and Server use `gemma4:12b-it-qat` for new local installations. Choose
  `gemma4:e4b-it-qat` for a less powerful PC or `qwen4:35b-a3b` on a workstation.
- `localrag server init --pc` uses the same local default when `--model` is
  omitted. `--answer-api` still requires an explicit model ID.

### Features introduced in 0.11.0

- [Web starts on CPU](#production-like-start). To keep NVIDIA acceleration
  after upgrading, add `-f docker-compose.web.gpu.yml` after `-f docker-compose.yml`.
  Keep your existing Compose project and volumes.
- Web and Server can use [OpenAI-compatible models](Readme.md#connect-model-apis)
  for answers, embeddings or both. Local models remain the default. Check the
  document folder before enabling an API. An embedding service receives file
  names and text during indexing. An answer service receives the question and
  retrieved passages.
- On Docker Desktop, `localrag server init --pc` prepares the Server keys and
  startup command. Use `--answer-api` to run without Ollama or `--embedding-api`
  with `--embedding-model` to connect a search model.
  See the [PowerShell example](docs/server/linux-nas.ru.md#модели-по-api).
- [Scanned PDFs](Readme.md#search-scanned-pdfs) can be indexed locally with
  `LOCALRAG_PDF_OCR=1`. Rebuild the image when changing this setting. An
  embedding API will also receive recognized text at indexing time.
- The question form shows which services will receive data. When an answer
  service offers several allowed models, choose one from the model list.

### Publishing v0.11.1

The desktop release for Docker Desktop on a PC uses the GitLab merge requests
into `dev` and from `dev` to `main`. The feature MR and the resulting `dev`
revision run the standard tests. The release MR and `main` run
`release_readiness` without publishing. After successful promotion, create
`v0.11.1` on that exact merged commit. Only the push of this tag selects
`github_publish_tag`. It requires the GitLab package, a matching `VERSION`
and a tag that points at the current GitLab `main`. It publishes the filtered
snapshot and tag together, followed by the GitHub release with its files.

For this PC release the independent benchmark review and the 30 Server and
30 Web answers have been deferred. No full qualification result is claimed.
Keep earlier results attached to their own revisions. The manual
`quality_gate_live` job remains available on `dev` for separately authorized
evaluation. Branch protections and project settings are unchanged.

### Other changes

- Base Docker stack is production-like and no longer bind-mounts source code.
- Development hot-reload moved to `docker-compose.dev.yml`.
- The 0.11.0 tag used `qwen3.5:9b`. An explicit `LLM_MODEL` still takes precedence.
- The recommended Ollama catalog now covers light, balanced, quality, RAG, and workstation profiles with current model generations.
- The embedding catalog adds Qwen3 Embedding and EmbeddingGemma alongside E5, BGE-M3, and GTE.
- Retrieval-specific embedding prompts and vector normalization are applied per model.
- FAISS metadata now invalidates indexes built with a different embedding model or adapter version.
- Compose uses [Ollama 0.40.26](https://github.com/ollama/ollama/releases/tag/v0.40.26).
  Workstation options include `qwen3.8:27b` and `qwen4:35b-a3b`.
  [Ollama added Qwen 4 in 0.40.21](https://github.com/ollama/ollama/releases/tag/v0.40.21).
  The catalog lists download sizes from the model registry. A listing does
  not establish local runtime performance or answer quality.
- App exposes runtime metadata via `GET /api/meta`.
- App exposes JSON liveness endpoint via `GET /api/health`.
- Root app UI emits localized SEO metadata, canonical URL, Open Graph tags, JSON-LD schema, and `X-Robots-Tag`.
- App exposes `GET /robots.txt` and `GET /sitemap.xml`; indexing remains opt-in through `SEO_INDEX_APP`.
- GitLab CI syntax-checks entrypoints before running tests.
- Root start scripts are release-first and tested on Windows and WSL.

## Release smoke checklist

This is the procedure for a full qualification run. The PC release decision
above defers the model benchmark. Keep its missing results open.

1. `pytest -q`
2. Start the stack with release defaults, not a developer-specific `.env` override
3. Verify `GET /api/health`
4. Verify `GET /api/meta` reports `default_model=gemma4:12b-it-qat`
5. Verify `GET /robots.txt` and `GET /sitemap.xml`
6. Open the UI and verify canonical, robots, Open Graph, and JSON-LD tags are present
7. Check that `GET /api/models/data` lists the expected default model as
   installed. Only then ask `Куда поехал Айболит?`
8. Verify the answer starts with `Айболит поехал в Африку.`
9. Switch answer role and verify the response updates
10. Open settings and verify model manager responds
11. Verify the approved benchmark and obtain separate [Server v2](docs/server/server-v1-evaluation.md)
    and [Web v2](docs/server/web-v2-evaluation.md) results for the same candidate.
    Each requires all 30 answers and independent whole-answer review.
    Keep the two successful checker outputs with the private run records.
    Match `candidate` and all three hashes in `benchmark` across both outputs
    and against the approved commit, seed, manifest and source packet.
    Check `model_sha256` against each approved model artifact. When one model
    is required, the two hashes must also match. Verify `report_sha256` and
    `review_sha256` against each protocol's own files. Missing fields or
    mismatches block qualification. Separately verify the running builds, corpus,
    index and retrieval settings on each target.

Run the Web smoke only during an approved live test window. It sends one
question after confirming a ready, nonempty index and the expected default
model and document path. Supply the final URL and host path for the approved
target. For full qualification, save stdout from the successful Web checker below in a
fresh private file named by `WEB_GATE_RESULT`. Use the same candidate, binding,
model and recorded search limit for the smoke.

```sh
python scripts/release_check.py --base-url "$LOCALRAG_EVAL_BASE_URL" \
  --expected-docs-path "$LOCALRAG_WEB_EXPECTED_DOCS_PATH" --expected-model gemma4:12b-it-qat \
  --candidate "$CANDIDATE_SHA" --web-gate-result "$WEB_GATE_RESULT" \
  --runtime-binding "$LOCALRAG_WEB_RUNTIME_BINDING" --topk "$LOCALRAG_WEB_EVAL_TOPK"
```

Before HTTP, the smoke checks the result against those inputs. It compares
the binding digest, candidate and index revision in `/api/meta` before and after
the question with the independent inputs. The full `web_eval_binding` object
remains supported for older reports. It also checks the three [Web v2 answer
headers](docs/server/web-v2-evaluation.md#independent-runtime-inputs). It uses
the release collection settings `archivist`, `balanced` and `ru`. The response
must contain at least one [Web v2 source block](docs/server/web-v2-evaluation.md#checking-the-same-web-target-before-release).
Each nonblank block needs a valid source header and counts toward the recorded
`--topk` limit, including filename records and repeated files. A violation
stops the check at `ask` without a retry. Keep the result with the job log.
Require `ok=true`, a successful `meta_after` step
and a matching `web_gate` record. Compare `web_gate.result_sha256` with
the SHA-256 of the exact checker output, including the final newline.

The local acceptance profile supplies this binding. Ordinary Web installations
omit it, so the bound check stops before the question. A separate diagnostic smoke can omit all three options
`--candidate`, `--web-gate-result` and `--runtime-binding`. This retains
the `analyst` role, default limit of eight and four requests. It accepts
ordinary preview labels and can check an answer without source blocks. In a local
checkout the path defaults to the first configured value in `.env` or
`.env.example`, preferring `HOST_DOCS_PATH` over `DOCS_PATH`.

The check stops on the first failure. Each response must return HTTP 200
and echo its request ID. GET requests send `Cache-Control: no-cache, no-store`.
Redirects are disabled. Both the `app` object in
`/api/health` and the response from `/api/meta` must match the expected
model and document path. The check rejects duplicate JSON keys, nonfinite
numbers and changes in the reported service, environment, instance ID,
release, version, build date or embedding model. The [Web v2 collector](docs/server/web-v2-evaluation.md#independent-runtime-inputs)
also checks for changes across the 30 questions. A final mismatch leaves
the report incomplete even when it contains all 30 answers.

The `models` step reads `GET /api/models/data` immediately before the
question. The Web form can fall back to another model when the configured
default is missing. Require `ok=true`, unique names in `installed`, and the
exact expected name both in that list and in `default_model`. An entry in
`recommended` alone is insufficient. If the inventory is unavailable or
inconsistent the check stops before `POST /api/ask`. The report omits the
inventory. [Web v2 qualification](docs/server/web-v2-evaluation.md#checking-the-selected-web-model)
uses the same inventory check and permits an explicitly selected non-default model.
Keep the model set stable during the check. These separate reads
cannot establish the model used during generation, its digest, the candidate
SHA or the index revision.

The default check looks for
the opening sentence in step 8 in a single successful answer field. A Web
form marked as an error fails even when the response status is 200. Keep
`scripts/web_response.py`, `scripts/assert_eval_gate.py` and
`scripts/benchmark_contract.py` alongside the release smoke script.
For a custom diagnostic question, pass `--answer-substring` to match text anywhere in
that field. Source excerpts are excluded. The JSON report keeps the step,
result and local request ID. The `base_url` and `payload` fields are null
to keep target details and answer content out of job logs.
This smoke covers one Web response. Full qualification requires both quality checks.

For Server and API-only recovery, follow the [rollback procedure](docs/server/linux-nas.ru.md#откат-на-отдельные-тома).
It includes PowerShell commands for Docker Desktop.
Before changing the service, retain the previous image ID, wheel, configuration,
volume inventory, trusted backup and a private [control question](docs/server/linux-nas.ru.md#контрольный-запрос-после-восстановления).
Record the control file's SHA-256 separately with the backup identity.
The [restore override](docker-compose.server.restore.yml) selects an existing
volume pair and disables building, pulling and automatic restarts for the app.
Record the host address and port before the update. The stock recovery check
expects one TCP binding at `127.0.0.1:7860` on the project's backend network.
For another loopback address or port, export `RESTORE_EXPECTED_BIND_ADDRESS`
and `RESTORE_EXPECTED_PORT` from that record. Check actual reachability and
Ollama isolation on the host before reopening traffic.
Before the update, record the old container's mode and its UI, admin, docs
and metrics flags. The [rollback procedure](docs/server/linux-nas.ru.md#откат-на-отдельные-тома)
requires all five settings as independent `RESTORE_EXPECTED_*` values.
Preserve the configured UI flag even in `api-only` mode. Authentication must
stay enabled. Check access with both key roles before reopening traffic.

For host model caches, retain the original Compose overrides before the
restore file. Record the absolute host path of the mounted E5 repository
and export it as `RESTORE_EXPECTED_E5_CACHE` only for that profile. The
verifier requires the read-only mount and both offline flags. If the
previous app disabled model changes, set
`RESTORE_EXPECTED_MODEL_CHANGES_ENABLED=0` from that record. The default
is `1`. Verify the running Ollama service's own mounts separately.

Keep the previous Compose files and the exact `LOCALRAG_DOCUMENTS_PATH` with
the backup. Restore the corpus at that path and preserve file modification
times to reuse the saved revision. Allow for a one-time rebuild if the index
lacks per-file sizes or modification times, or the Compose snapshot lacks
`corpus_bind_sha256`.

Keep the previous `LOCALRAG_PDF_OCR` setting with the index. If the backup used
OCR, keep it enabled in Compose and set `RESTORE_EXPECTED_PDF_OCR=1` for the
verifier. An older installation without this option uses `0`. Switching modes
rebuilds the index.

Record `LLM_MODEL`, `LOCALRAG_ALLOWED_MODELS` and `EMBED_MODEL` from the old
container. Compare the first two with `localrag models list --json` before
selecting the control question. Reconcile any temporary API changes first.
Check the embedding name against `embedding_model` in the trusted backup's
`index.meta.json`. A different embedding model can trigger a rebuild at startup.
For recovery, export `RESTORE_EXPECTED_LLM_MODEL`, `RESTORE_EXPECTED_ALLOWED_MODELS`
and `RESTORE_EXPECTED_EMBED_MODEL` from that independent record. On
`model_mismatch`, keep the container stopped and check Compose overrides.
After startup, verify the default and ordered list again before the control
query. Check model artifacts separately, since tags can refer to new weights.

On the Docker host, record the absolute restored corpus and current
hash-file paths separately from the container. Pipe its inspect output to
[the verifier](docker/verify_candidate.py) with `--restore-container` and the
full container ID as shown in the rollback procedure. Require exit 0 and
`ok=true` before starting that exact container. Save only the result and
compare both IDs. Check backup contents and device settings separately.

Only in an authorized live window, use `python scripts/server_eval.py check-restored`
with that control, the verified server URL and a current query key file. Pass
the digest recorded before the update as `--control-sha256`. Require
`control_sha256_verified=true` and compare `control_sha256` with that record.
It checks the saved index before and after one question. Keep the report and
the image and backup identities together. A rebuild, a different revision or a
passage from another path fails the check. Keep traffic closed on failure.
This command never qualifies a release or changes the benchmark.

The Web v2 release commands use [dataset 3.0.0](docs/server/benchmark-v2-contract.md#edition-question-in-dataset-300).
It still requires independent source approval. Use the same explicit seed and
manifest for Server, Web and the manual quality job. The reports keep schema v2.
Use the [local acceptance command](docs/server/web-v2-evaluation.md#local-web-acceptance-on-docker-desktop)
in an isolated network namespace. A separate CI runner cannot access another
container's loopback interface. Keep the listener private.

First obtain the approved candidate, model, corpus, index and resource window.
Provide the approved benchmark,
the matching private source packet and measured expected runtime binding. Collect
all thirty responses, then independently review every whole answer against the
actual sources. A review must bind the exact raw report and answer hashes.

Choose a new private report path for each attempt, including diagnostics.
Keep the [Web](docs/server/web-v2-evaluation.md#preserving-collected-reports)
and [Server](docs/server/server-v1-evaluation.md#preserving-collected-reports)
outputs separate. On a file conflict, stop before review or checking. The
requested path holds a different run. Inspect any `recovery_file` beside it
and establish which run it belongs to and whether collection completed.

Set `LOCALRAG_WEB_EVAL_TOPK` from the independently recorded retrieval limit
for this run (an integer from 1 to 50). Use the same value during collection,
offline review and CI. The policy hash in a Web v2 report cannot provide it.

```sh
python scripts/model_eval.py --base-url "$LOCALRAG_EVAL_BASE_URL" --seed-file eval/benchmarks/rag_eval_extended.v3.json --benchmark-manifest eval/benchmarks/rag_eval_extended.v3.manifest.json --source-packet-dir "$LOCALRAG_WEB_SOURCE_PACKET_DIR" --runtime-binding "$LOCALRAG_WEB_RUNTIME_BINDING" --candidate "$CANDIDATE_SHA" --models gemma4:12b-it-qat --topk "$LOCALRAG_WEB_EVAL_TOPK" --output "$LOCALRAG_WEB_EVAL_REPORT"
# Independently create LOCALRAG_WEB_EVAL_REVIEW only after reading all answers/sources.
python scripts/assert_eval_gate.py --seed-file eval/benchmarks/rag_eval_extended.v3.json --benchmark-manifest eval/benchmarks/rag_eval_extended.v3.manifest.json --report "$LOCALRAG_WEB_EVAL_REPORT" --review "$LOCALRAG_WEB_EVAL_REVIEW" --runtime-binding "$LOCALRAG_WEB_RUNTIME_BINDING" --source-packet-dir "$LOCALRAG_WEB_SOURCE_PACKET_DIR" --candidate "$CANDIDATE_SHA" --model gemma4:12b-it-qat --topk "$LOCALRAG_WEB_EVAL_TOPK" --min-strict 1.0 --min-loose 1.0 --min-hit-ratio 1.0
```

Full protocol, evidence schemas, missing-runtime behavior and operator input
requirements: [Web-v2 evaluation](docs/server/web-v2-evaluation.md). Source approval
does not authorize model execution; bounded hits do not prove whole-answer facts.
Server JSON reports cannot close the Web gate. Preserve all historical raw reports,
the original seed and the RAG-002/tiny negative evidence.

Explicit historical collection (nonqualifying, also requires separate resources):

```sh
python scripts/model_eval.py --legacy-diagnostic --base-url "$LOCALRAG_EVAL_BASE_URL" --seed-file eval/rag_eval_extended.json --models gemma4:12b-it-qat --output "$LEGACY_DIAGNOSTIC_REPORT"
```

GitLab manual quality gate:

- Job: `quality_gate_live`
- Supply the recorded `LOCALRAG_WEB_EVAL_TOPK` separately. In
  `temp/web-v2-gate-result.json`, verify `topk_explicit=true` and compare
  `topk`, `candidate`, `model_sha256`, all three hashes in `benchmark`,
  `binding_sha256`, `report_sha256` and `review_sha256`
  with the independent record for this run.
- Required readable operator-provided paths: `LOCALRAG_WEB_EVAL_REPORT`,
  `LOCALRAG_WEB_EVAL_REVIEW`, `LOCALRAG_WEB_RUNTIME_BINDING`,
  `LOCALRAG_WEB_SOURCE_PACKET_DIR`. Provision them securely outside tracked source;
  a directory must actually be mounted/available inside the runner job.
- The job checks previously collected/reviewed Web-v2 evidence against
  `CI_COMMIT_SHA`; it performs no full30 collection. Collection and manual
  review are separate authorized steps; rerunning collection invalidates the old
  report-bound review. After artifact validation, the job retains the existing
  live release smoke (including one model ask), requiring `LOCALRAG_EVAL_BASE_URL`
  and explicit `LOCALRAG_WEB_EXPECTED_DOCS_PATH`. Only trigger this manual job in
  a separately authorized live smoke/resource window on the verified candidate.
  The smoke reads the preceding `temp/web-v2-gate-result.json`. Check its
  `web_gate.candidate`, `binding_sha256`, `topk` and `result_sha256` in the
  job log against the commit, binding, limit and gate artifact.
  Saved report validation does not replace runtime smoke.
- This job is manual. A skipped or failed run provides no evidence of model
  quality. For full qualification, retain the successful job for the exact
  candidate along with the independent review.

## Release smoke without local overrides

If a local `.env` file exists, it overrides runtime defaults for model and documents path.
For an authorized live smoke, start the stack with release defaults or an isolated environment.

Example:

```sh
docker compose --env-file .env.example up --build -d
```

## Release packaging

Create a release archive with checksum and manifest:

```sh
python scripts/package_release.py --source-ref "$CANDIDATE_SHA"
```

Artifacts are written to `dist/`:

- `LocalRAG-v<version>.zip`
- `LocalRAG-v<version>.zip.sha256`
- `release-manifest.json`

The CI package job also builds the Python wheel and writes its SHA-256 file.

Check the ZIP with `zipinfo -l` before using it as a Linux build context.
The packager records regular files as `0644` and Git executables as `0755`.
Verify access after extraction and after the service drops privileges. See the
[publication checks](docs/server/publication-readiness.md) for the scope of these modes.

## Development start

```sh
docker compose -f docker-compose.yml -f docker-compose.dev.yml up --build
```

## Production-like start

LocalRAG Web and Ollama use the CPU by default. Choose one command in the project directory.
Keep the same Compose project, mounts and volumes when switching modes or updating.

```sh
docker compose up -d --build
```

For NVIDIA acceleration, including upgrades from the previous GPU-only configuration,
give Docker access to the GPU and use this command instead.

```sh
docker compose -f docker-compose.yml -f docker-compose.web.gpu.yml up -d --build
```

The two modes use separate Web images. To switch back to the CPU, run the first
command. For development, append `-f docker-compose.dev.yml` after the other
`-f` arguments and before `up`. The start scripts use the CPU configuration.

```powershell
.\start_localrag.bat
```

```bash
bash start_localrag.sh
```

## GitHub publish from GitLab CI

Create the approved GitLab tag only after the release MR and main pipeline
succeed. The destination is [Sergey360/LocalRAG](https://github.com/Sergey360/LocalRAG).
The job uses `GITHUB_PUSH_TOKEN` from GitLab CI variables. Never add it to
an environment template or release notes. The public snapshot uses the
[public file selection](docs/server/publication-readiness.md) from the tagged
commit. Private history and operator files stay in GitLab.

A conflicting GitHub tag stops both Git updates. Do not move an existing tag.
If release creation fails after the Git push, preserve the snapshot and check
the release or draft for that tag before resuming missing uploads. A Git tag
alone does not confirm that the ZIP, wheel and their checksums are available.
