# LocalRAG Server API v1 contract

Status: contract_ready, 2026-10-14. Backend branch: codex/localrag-server-api-20261014.
This contract refines the concept; examples there are provisional.

## Startup and environment

- ASGI entry point: `main:app`. CLI serve must set environment before importing main / invoking uvicorn.
- Exactly one Uvicorn worker, no reload in server/api-only. `python main.py` reads `LOCALRAG_HOST` (default 127.0.0.1), `PORT` (7860), workers=1.
- `LOCALRAG_MODE=web|server|api-only` (default web). Server modes require auth; explicitly disabling it is a configuration error.
- `LOCALRAG_UI_ENABLED=0|1`: default 1 in web, 0 in server; api-only always disables UI.
- `LOCALRAG_AUTH_ENABLED=0|1`: default 0 in web, mandatory 1 in server/api-only.
- `LOCALRAG_API_KEYS_FILE`: JSON secret file, read at startup; restart rotates keys. Format below. No raw keys in environment/config output.
- Configuration and key file validation precede the ML imports. On failure, direct Python startup and Uvicorn loading `main:app` exit with code 1 and a short diagnostic on stderr. The message names the setting or problem without its value, paths, key material or a traceback. The image entrypoint can reject the supplied secret earlier with code 78.
- `LOCALRAG_ADMIN_ENABLED=0|1` (default 1); disabled admin yields 403 even for admin keys.
- `LOCALRAG_MODEL_CHANGES_ENABLED=0|1` (default 1) controls the v1 pull and delete operations. The [Ollama models override](../../docker-compose.server.ollama-models.yml) sets it to 0 and mounts only the host's model directory read-only. This leaves index rebuilds, job status and model selection available to an authorized administrator.
- `LOCALRAG_DOCS_ROOT` takes precedence over `DOCS_PATH`, pins the server corpus. Legacy saved paths cannot override it in server modes. `INDEX_PATH`, `OLLAMA_BASE_URL`, `LLM_MODEL`, `EMBED_MODEL`, `HF_HOME` retain existing meaning/defaults.
- Only `web` saves preferences in `INDEX_PATH/app_state.json`. Both `server` and `api-only` use the configured corpus and embedding model and keep the list of prepared models in memory. They can warn about a damaged preferences file, but never create or update it. Reloading or rebuilding the index does not require write access to this file. Keep the index volume writable and separate from any active Web installation.
- `LOCALRAG_ALLOWED_MODELS` is a comma-separated list. When omitted, it defaults to the effective `LLM_MODEL` (gemma4:12b-it-qat), including in server Compose. An explicit empty list or a list missing the default model prevents startup. A query must use an allowed and installed model. An explicit name must match a configured string exactly. For example, allowing only `team/text` does not authorize an explicit request for `team/text:latest`.
- The server uses Ollama's model identity for inventory checks and deletion guards. This accounts for case, the default registry, namespace and tag, and source suffixes. If the inventory lists `team/text:latest` and the configured name is `team/text`, the latter is available and returned as configured. Both spellings are protected when that model is active. A different tag remains distinct.
- `LOCALRAG_MAX_QUEUE_SIZE` (8, waiting requests; 0 allowed), `LOCALRAG_MAX_CONCURRENT_QUERIES` (must be 1), `LOCALRAG_QUERY_TIMEOUT_SECONDS` (300, includes waiting), `LOCALRAG_MAX_BODY_BYTES` (65536), `LOCALRAG_MAX_QUESTION_CHARS` (8000, maximum 8000), `LOCALRAG_MAX_TOP_K` (50, maximum 50).
- `LOCALRAG_DOCS_ENABLED`, `LOCALRAG_METRICS_ENABLED`: default 1 in web, 0 in server; enabled server access requires admin.
- No cross-origin access enabled by default. TLS is provided by the deployment proxy.

## Keys and authorization

`Authorization: Bearer <opaque-secret>`; query strings/cookies never authenticate. Generate at least 32 random bytes (e.g. token_urlsafe(32)); keep the raw key with the client. Store SHA256 of its UTF-8 bytes in the server secret:
```json
{"keys":[{"id":"laptop","role":"query","sha256":"<64 lowercase hexadecimal characters>"},{"id":"operator","role":"admin","sha256":"<64 lowercase hexadecimal characters>"}]}
```
Multiple keys supported; ids are non-secret labels, roles query/admin. Admin includes query rights. Invalid/missing key = 401 with WWW-Authenticate: Bearer; insufficient rights = 403. Bad/missing server secret fails startup closed.

The UTF-8 file may include a BOM and must fit within 65,536 bytes including whitespace. Supply 1–100 records with unique IDs and unique hashes. Duplicate JSON field names anywhere in the file invalidate the entire secret. In particular, supplying two roles for one key cannot grant access based on their order.

On POSIX the secret file must not be world-readable or group/other-writable: use mode 0600 (or 0440 with a service-readable owner/group). Docker secret mounts must satisfy the same requirement; a default world-readable 0444 mount is rejected. On Windows protect it with ACLs. No API returns stored hashes or key ids.

Server modes block legacy admin/model/filesystem/config endpoints (404 after authorization), even for admin: use v1 to preserve concurrency and corpus constraints. All remaining legacy/UI surfaces require admin, except /api/ask may use query rights when UI is explicitly enabled. UI disabled means legacy/UI routes are unavailable. /api/meta and /api/health are unavailable in server modes: use v1 index/config and new health routes. Swagger/OpenAPI/redoc/metrics are disabled by default, admin-protected when enabled. Web mode retains its local legacy behavior.

### Shared roles

Only local `web` mode allows reading or replacing the full role list at `/api/profile/custom-roles` and downloading it at `/api/profile/custom-roles/export`. The export includes instructions. Keep it private. In server modes these routes return 403 for a query key and 404 for an authorized admin. Use `GET /api/v1/roles` for public role fields.

Web expects a JSON object with `custom_roles` on POST. Each role requires a unique `custom-` ID, a name or label and a prompt. The API accepts both spellings of `answer_language`, `default_model` and `default_style` used in Web exports, including `answerLanguage`, `defaultModel` and `defaultStyle`. Conflicting aliases, repeated JSON keys, malformed entries and missing lists fail with 422. Send an explicit empty list to reset. The browser asks for confirmation before importing an empty list.

Failed writes return 500 and leave the previous file in place. Editing other settings alone does not submit the role list. Two explicit replacements use the last successful write. Profile replacement and runtime configuration are separate requests. If the latter fails, the saved profile remains in effect.

### Optional server UI

The explicit optional server UI allowlist is /, /static/*, /app-static/*, /api/ask, /api/lang, /api/lang_switch. All other legacy routes, including history/status/settings routes, are unavailable in server modes. This is a limited admin-view/query surface; the full existing local UI runs in web mode. Query-key HTML answers use relative source labels and suppress admin debug. API queries always require the typed result; the historical tuple seam is accepted only by Web extensions.

With the optional server UI enabled, `GET /` and `POST /api/lang_switch` render the query form. Both require admin authorization, including requests for the page's static assets. The form lists allowed model names and role IDs and labels. When model APIs are enabled, the form identifies the host and data sent for each role. Loading it does not check the live model inventory or expose role instructions, local paths, provider URL paths or credentials. The browser keeps an unsent draft in memory during a language change. Changing the question or its options clears the previous result. The server does not create local Web history sessions for the page or its answers.

`POST /api/ask` returns HTML and uses the same query admission, index checks, model allowlist, role policy and structured retrieval as v1. Leave the model, style or answer language on automatic to inherit the server's selection. An unavailable explicit model produces an error. If no answer language is specified, the role setting takes precedence over the interface language. The server ignores local prompt overrides. Local `web` mode still supports browser prompt overrides, history and tuple-based extensions.

Each visible passage in the built-in form has its own `<pre>` block. A Markdown rule (`---`) or a quoted source label in the document stays in the passage. The server uses relative labels from the same sources as v1. The form translates the page and line labels and escapes both the label and the excerpt. The `context_chunks` event field and `localrag_retrieval_context_chunks` histogram count displayed blocks.

The local Web form displays paths using its host mount settings. For a relative filename in a saved index, both the excerpt and the debug panel resolve that filename against the document root selected for the query. The server form and API keep the corpus-relative path.

`MAX_CONTEXT_DISPLAY_CHARS` limits the preview before translation and HTML escaping. The default is 2,000 characters, including the labels and separators of the text representation. A partial excerpt can fit, but the form omits an incomplete label and shows a notice outside the passages. The display limit leaves the model input and the v1 source list unchanged.

The page has no login or token storage. Provide a trusted, authenticated path that delivers the appropriate Bearer header on each request. Verify the page, assets, language switch and form submission through the intended browser and proxy. Never attach a shared admin credential to anonymous traffic or place it in a URL.

For an offline interaction check, use a test environment with the server dependencies, pytest, Playwright and its Chromium binary already installed. Run `python -m pytest -q tests/server_form_browser.py` from the repository root. This opt-in test routes browser requests through a FastAPI test client with a fixture admin header, an in-memory corpus and a simulated model. It does not check the proxy.

## JSON endpoints

All schemas reject unknown fields. Version 1 has no streaming or uploads.

Use each field name only once per JSON object. Names are case-sensitive and compared after decoding JSON escapes. For example, `"question"` and `"qu\u0065stion"` name the same field. Different objects may use the same name.

After authorization and body size checks, a repeated field or invalid JSON encoding in a v1 request body returns 422 `validation_error`. The server does not run a query, change configuration or enqueue a job. This rule also applies when both values are identical.

When authentication is enabled, send exactly one `Authorization` header to protected endpoints. Missing, invalid or repeated credentials return 401. A valid key without the required role returns 403. The two public health checks remain accessible without credentials.

Use a separate, non-sensitive `X-Request-ID`. The application replaces an invalid ID or one containing a presented Bearer token or its hexadecimal SHA-256 digest. This also applies to rejected credentials and public requests. The check compares against the credentials on that request only. Use the **response** header to locate the event. The same ID appears in the answer, error or new job record.

The application sends `Cache-Control: no-store` on public health checks and v1 responses, including errors. Keep caching disabled for those routes at the proxy. Forward the request ID to the application and return its response header unchanged.

For each GET the CLI sends `Cache-Control: no-cache, no-store` and generates a new `X-Request-ID` unless you specify `--request-id`. Choose a different ID for each poll. A successful HTTP read requires exactly one matching response header. If it is missing, repeated or different, the CLI returns `invalid_response` (exit 4) without displaying the body or retrying. Reusing an ID or having a proxy rewrite the response header can hide a stale reply.

On HTTP success for a query or a new job, the CLI checks the JSON `request_id` against both the supplied `--request-id` and the response `X-Request-ID` when present. A duplicate header, a mismatch or a missing required ID produces `invalid_response` (exit 4) without printing the result or replaying the request. When neither ID is supplied, older replies may omit the field. On job polling the record keeps the submission ID, while the HTTP header identifies the poll. The CLI rejects a job record whose submission ID contains the client's current key or its SHA-256 digest. It also rejects such a `--request-id` before sending the request. Public `status` does not open the key file.

The CLI rejects a repeated field anywhere in a successful JSON response with `invalid_response` (exit 4). It prints no answer or job receipt and never resends the command. If an HTTP error body contains a repeated field, the CLI ignores the body and uses the HTTP status and a safe request ID when available.

| Method / path | Right | Success / body |
| --- | --- | --- |
| POST /api/v1/query | query | 200 AnswerResult |
| GET /api/v1/index | query | 200 IndexStatus |
| GET /api/v1/models | query | 200 {"default_model":string,"models":[{"name":string,"available":bool}]} |
| GET /api/v1/roles | query | 200 {"default_role":"analyst","roles":[{"id":string,"name":string,"custom":bool}],"styles":["concise","balanced","detailed"],"languages":["en","ru","nl","zh","he"]} |
| GET /api/v1/admin/config | admin | 200 safe effective configuration |
| PATCH /api/v1/admin/config | admin | 200 safe configuration; JSON optional default_model and/or allowed_models only, at least one field required |
| POST /api/v1/index/rebuild | admin | 202 Job; empty object or absent body |
| POST /api/v1/admin/models/pull | admin | 202 Job; {"model":string} |
| DELETE /api/v1/admin/models/{model:path} | admin | 202 Job; model is percent-encoded as a path segment, / and : supported |
| GET /api/v1/jobs/{job_id} | admin | 200 Job; unknown id 404 |
| GET /health/live | public | 200 {"status":"live"} |
| GET /health/ready | public | 200 {"status":"ready"} or 503 {"status":"not_ready"}; no dependency/path details |

QueryRequest:
```json
{"question":"What are the obligations?","model":"gemma4:12b-it-qat","role":"analyst","role_style":"balanced","answer_language":"en","top_k":8,"include_sources":true}
```
question required, stripped nonblank, <=8000 chars. Optional model defaults to allowed available role/default model; explicit disallowed = 403, explicit unavailable = 503. role defaults analyst; built-in or existing server custom id, unknown = 422. role_style omitted/null inherits custom/default balanced. answer_language omitted/null inherits custom/default en; otherwise en/ru/nl/zh/he. include_sources defaults true. Client cannot send arbitrary custom prompt or debug payload.

An omitted `top_k` defaults to the smaller of 8 and `LOCALRAG_MAX_TOP_K`. An explicit value must be an integer from 1 through the configured maximum (at most 50). Null and out-of-range values return 422 before retrieval. The CLI omits this field unless given `--top-k`.

Each retrieved fragment uses one slot, including a filename header or another passage from the same file. The server checks the source count against the effective `top_k` before applying `include_sources`. If a provider exceeds that limit, the API returns HTTP 500 `internal_error` and the server form shows an error. Neither exposes a partial result. The CLI checks the response against the requested limit, or the upper bound of eight when the option was omitted. An excess source causes `invalid_response` (exit 4) before either output format is rendered.

AnswerResult:
```json
{"request_id":"req_123","answer":"...","model":"gemma4:12b-it-qat","answer_language":"en","role":"analyst","role_style":"balanced","sources":[{"file":"contracts/agreement.pdf","page":12,"line_start":31,"line_end":48,"excerpt":"...","score":32.4,"score_kind":"hybrid_rank","synthetic":false}],"index_revision":"idx_<opaque>","duration_ms":8421}
```
Each `SourceRef` comes from the same retrieval snapshot used to answer the question. The `file` field is a POSIX path relative to the resolved corpus root. Retrieval excludes symlinks and paths outside that root. Page and line numbers start at one. PDF line numbers restart on each page. Unpaginated text has a null page. Generated filename headers have `synthetic=true` and null page and line numbers. Each `excerpt` contains at most 2,000 characters. With `include_sources=false` the same search runs and the response contains an empty source list. The index revision changes on rebuild and persists with the index. The duration includes queue time.

The built-in backend prepares the citations and display excerpts before requesting an answer. If the selected files share a name, the answer and language repair prompts use the corresponding relative paths, such as `north/schedule.txt` and `south/schedule.txt`. Several chunks from a single file retain the short name. The display limit does not shorten the text sent to the model.

In `server` and `api-only` modes, a document removed from the corpus or replaced by a directory after indexing is excluded from keyword and vector results. Other eligible files can still answer the question.

If a selected file's size or modification time has changed since indexing, the server stops before generation, even with `include_sources=false`. The response is HTTP 503 `index_not_ready` with `X-LocalRAG-Index-Status: changes_detected`. The index keeps its revision and reports `needs_reindex=true`. Questions using only unchanged files can still succeed with a warning in the answer language. An administrator can run `localrag index rebuild` to refresh the corpus.

If no eligible passages remain or a selected path fails the corpus check after ranking, the API returns HTTP 503 `index_not_ready` before sending any text for generation. This also applies when sources are hidden. Readiness reports the loaded index and can still be healthy. Check access to the documents folder on the server.

The search filters stopwords before and after removing Russian word endings. This keeps the question word «Когда» from selecting a file by itself while preserving an explicit title such as «Когда цветут сады» in quotes. A generated header can match the title. Its labels and repeated filename contribute no body matches or PDF page bonus. When the search selects a file by title, available passages from that file precede its generated header, even at `top_k=1`. The header can still appear if there is room or it is the only candidate for that file.

Within a file matched by a quoted title, passages rank first by matches for other quoted phrases, then by matches for question words outside the recognized titles. Repeated titles still break ties. The search applies the same normalization to quotations and body text. The words must occur together in order. For example, `"night service"` does not match “overnight service”. Chinese phrases written entirely in Han characters can match within continuous text. Excerpts keep the original spelling, punctuation and line numbers.

If no quoted title or filename matches, the search first looks for files with a quoted phrase in the text. If it finds any, it selects passages from those files. For example, when you ask about registration for `"Northern Lights"`, a notice naming that event takes priority over `Registration.txt` about a different event.

To compare two events, quote both names and request at least two passages. When the names occur only in the text, the search reserves space for passages that add a new quoted phrase before filling the remaining slots with repeats or filename headers. This also works for separate entries in one timetable. A passage mentioning both names can cover both phrases. Selection still uses the original search and the limit of four passages per file.

A quoted filename with a supported extension matches the exact basename or the full case-sensitive corpus-relative POSIX path. Use `"south/schedule.txt"` to prefer the southern schedule or `"schedule.txt"` to include copies in different folders. The server compares these names against retrieved metadata only. Other files can still appear in the results. Check the returned `file` before relying on an answer.

If you quote both an event and a filename, passages from that file come first when available. For example, asking about `"Northern Lights"` in `"meetings/News.txt"` prioritizes the event notice in that file even when the corpus contains `archive/Northern Lights.txt`. With `top_k=1` only the first passage is sent for generation. A larger limit leaves room for other matching titles.

When `top_k` is at least two, the search reserves space for one available passage per distinct quoted title, in source rank order. It recognizes straight double quotes and guillemets around phrases of up to 160 characters with at least five characters after normalization. It matches whole words in the normalized filename stem. For example, `"Harbor"` matches `Harbor (2025).txt` and excludes `Harborside.txt` from that reservation. A filename that matches several titles counts toward the longest match. Other qualifying files with the same title get the next slots before extra passages and generated headers. With two matching files named `north/schedule.txt` and `south/schedule.txt`, a query quoting `"schedule"` with `top_k=2` gets one passage from each. This allocation uses only candidates from the original search.

The unbounded `score` combines lexical and vector signals within one query and is rounded to three decimal places. Its `score_kind` is `hybrid_rank`, or null if the score is absent. Use the returned order for rank, since grouping by source and preferring passages can place a lower score first. Scores do not measure confidence and cannot be compared across queries.

For a long CSV, the search can show line 1 separately so you can identify the columns. It uses the indexed text available in the same search. This citation can replace a weaker, redundant passage from the same file. It counts toward `top_k` and has null `score` and `score_kind`. A single requested passage keeps the original match.

The lexical scan considers up to `DOC_SCAN_LIMIT` fragments (12,000 by default) in index order. When you quote a filename or path, text from matching files takes priority within that limit, even if those files occur later in the index. The scan makes room for one passage per matching file before keeping extra passages from the same file. Every permitted vector hit receives the same text, title and quality checks regardless of its position in the index. A fragment found by both searches counts once. With the scan disabled (`DOC_SCAN_LIMIT=0`), only vector hits can enter the ranking. The server still checks corpus paths before retrieval.

For a nonnegative scan limit the server keeps at most that many distinct permitted document IDs in the temporary lexical lookup. It counts permitted positions to set the limit for ranking. To compensate for excluded positions in the loaded index, a single vector search can fetch extra hits up to `MAX_VECTOR_CANDIDATES`. If removed files occupy that entire window, rebuild the index. The server releases the lookup before requesting the answer.

The corpus scan, vector results and final citations each check their paths independently. Within each pass, chunks with the same exact path string share one filesystem check. A new request starts with fresh checks. Each passage keeps its own page, line range and score.

Before printing either format, `ask` checks the metadata supplied in the reply. Each returned `model`, `role`, `role_style` and `answer_language` must be a nonblank string and match any corresponding explicit option exactly, including the model tag. The server chooses defaults. A returned `index_revision` must be null or a nonblank string and `duration_ms` must be a nonnegative integer. The CLI accepts older replies that omit these fields and preserves extensions. A mismatch or invalid value causes `invalid_response` (exit 4) without printing the answer or retrying.

Both HTML forms use the configured `TOP_K` default (8 unless overridden), limited to 1 through `LOCALRAG_MAX_TOP_K`. The control counts passages, including multiple matches in a single document. Local Web retains the unsent question, role, available model and passage limit in the tab when the interface language changes. The built-in Web form sends `require_selected_model=1`. If the selected model disappeared before submission, the response updates the choices without running retrieval or generation. The user can choose another model and resubmit the saved question. Legacy Web clients that omit the flag keep automatic fallback for Ollama. With an answer API, unavailable explicit selections fail even for legacy clients. This flag applies only to the local Web form.

Both built-in forms show elapsed browser time while a request is pending. The interactive terminal and both forms show the selected model and the server's query time in seconds below the answer. The timer starts before queue admission and covers retrieval, generation and any language correction. Client network latency is excluded. The CLI omits missing metadata and unsafe model labels. Redirected plain text keeps the answer and citations only. JSON retains `duration_ms` in milliseconds.

The CLI validates the entire source list before printing either format. With `ask --no-sources` it accepts an empty or omitted list. A nonempty list in this mode, an invalid relative path, an oversized excerpt or inconsistent ranking fields cause `invalid_response` (exit 4) without a retry. The CLI accepts an omitted `score_kind` for compatibility. When supplied, it must be `hybrid_rank` for a numeric score and null otherwise. Only the server checks filesystem containment.

### Optional model APIs

For a new Server setup on Docker Desktop, run this from the project root with your own folder, URLs and model IDs.

```sh
localrag server init --pc ./files --model team/Chat-v2 --answer-api http://host.docker.internal:1234/v1 --embedding-model team/search-v1 --embedding-api http://host.docker.internal:8080/v1
```

Set any provider keys in `.env.server` before starting the service. They are never CLI arguments. Omit both search options to keep local embeddings. Omit `--answer-api` and specify an Ollama model to use the NVIDIA PC profile for answers. With `--answer-api` the suggested launch command starts only the app.

An operator can connect either model role to an OpenAI-compatible API in Web, Server or API-only mode. Both remain local by default. Configure a final base URL such as `https://models.example.org/v1` for each enabled role. Credentials are separate optional bearer tokens. Only the operator can change an endpoint or token by restarting with new settings. See the [Compose examples](linux-nas.ru.md#модели-по-api).

| Role | Model and connection | Requests and data |
| --- | --- | --- |
| Answers | `LLM_MODEL`, `LOCALRAG_ANSWER_API_BASE_URL`, `LOCALRAG_ANSWER_API_KEY` | `GET /models` for inventory. `POST /chat/completions` with the question, instructions, context and citations in one user message. A language correction also includes the draft. |
| Search | `EMBED_MODEL`, `LOCALRAG_EMBEDDING_API_BASE_URL`, `LOCALRAG_EMBEDDING_API_KEY` | `POST /embeddings` with document fragments and file names during indexing, which may start on launch, and the query text during retrieval. |

On first use of either API, Web starts with the operator's configured document folder (`HOST_DOCS_PATH` or, if unset, `DOCS_PATH`). A different folder selected in Web is remembered for the same endpoints and path settings. Changing an endpoint starts from the configured folder again. Turning both connections off restores the local selection. Server continues to use the operator's mounted corpus.

With a mounted Web folder, `HOST_FS_ROOT` is the base for both Windows and POSIX host paths. A different host root invalidates the search index even if the mount point stays the same. If a folder is unavailable or outside the mount, Web endpoints `POST /api/docs-path` and `POST /api/runtime-config` return 400 with `code: invalid_docs_path` and leave the active folder unchanged.

Web stores the size and last modification time of indexed files. With an API enabled, it rebuilds older indexes lacking file versions. Before submitting passages to the answer API, Web checks the selected sources again. A missing or changed source stops the submission and offers an index update. If edits preserve both size and modification time, rebuild the index manually.

API model IDs are case-sensitive. Web only offers IDs from `LOCALRAG_ALLOWED_MODELS`, which defaults to `LLM_MODEL`. Server uses its current allowed list and default, including authorized runtime changes. A missing selected model never causes automatic selection of another API model. The answer API disables pull and delete. The embedding API overrides the saved Web embedding choice without replacing it. The snapshot records the embedding model and an adapter version tied to the base URL. Rotating a token or changing the answer model leaves compatible vectors usable.

Each API request requires HTTP 200 without redirects. No LocalRAG client credentials are forwarded. Chat uses `stream: false` and requires a complete, nonblank text message with `finish_reason: "stop"`. Embeddings use batches of up to 32 inputs and must return indexed, nonzero finite vectors of consistent dimension. A dependency failure during a query yields HTTP 503 `dependency_unavailable` without provider diagnostics or a retry on another backend. If only optional language correction fails, the completed draft is retained. A query deadline still applies.

### Local Ollama

Set `OLLAMA_BASE_URL` to the final service URL. The adapter requires a direct HTTP 200 for inventory, generation, pull and delete. It never follows redirects or accepts 206 Partial Content as confirmation. The catalogue, generation response and each nonblank pull event must be UTF-8 JSON with unique object keys. Duplicate fields such as conflicting `done`, `models` or `status` invalidate the response.

When the server disables model changes or all administrative operations, the list response also includes the top-level boolean `"model_changes_enabled": false`. Otherwise the field is omitted for compatibility. This field describes server policy. A query key never grants access to the write routes. With the field set to false, the CLI lists available models without suggesting a download.

An authenticated administrator on a server with read-only models receives HTTP 403 `model_changes_disabled` for a valid v1 pull or delete request. No job is created and Ollama receives no write request. When all administrative operations are disabled, the general 403 `forbidden` response takes precedence.

An unreachable or malformed model catalogue causes HTTP 503 `dependency_unavailable` on `GET /api/v1/models` and queries requiring that inventory. A valid empty catalogue yields 200 with all allowed names marked unavailable. An allowed query with no eligible model then fails with 503 `model_unavailable`.

The initial non-streaming Ollama generation must identify the requested model, finish with `done=true`, and contain nonblank text and no error. [Ollama can set `done=true` at the output limit](https://github.com/ollama/ollama/blob/v0.33.3/llm/llama_server.go#L1602-L1618). The optional `done_reason` must equal `stop` when present. A truncated (`length`) or otherwise invalid response yields 503 `dependency_unavailable` without partial text. If only the optional language correction fails, the original answer is kept. The client does not retry the POST automatically.

The query service uses the resolved answer language for generation and optional language correction. Language names in a custom role do not override that choice. For Russian, Simplified Chinese and Hebrew, a draft written entirely in Latin script can trigger one correction using the same retrieved context. For example, the standalone sentence `The report is due Friday.` triggers correction. A URL or a short direct quotation alone normally does not. This check uses writing systems as a heuristic. The `answer_language` field identifies the requested language and cannot guarantee the language of the delivered text.

After correction the built-in pipeline preserves the complete text, trimming outer whitespace. It can still prepend the existing index-change notice. It does not replace sentences or append claims inferred from filenames, initials, headings or label matches. Both prompts ask for claims grounded in document text and distinguish authors, co-authors, editors and compilers. The model's factual accuracy still requires review.

On rebuild, `line_start` and `line_end` identify the lines containing the first and last characters of the matched chunk, inclusive. Counting starts at one for each text file or each PDF page's extracted text. LF, CRLF and CR each count as one line break, including in files with mixed endings. Both fields are `null` if the split offset is missing, invalid or does not match the chunk text.

Filename metadata cannot supply text offsets for page one. The prompt and plain-text CLI identify these generated headers as `filename metadata` without page or line numbers. New headers preserve the filename without assigning a publishing role to parenthesized text. Older indexes retain their stored headers and line ranges until rebuilt. Both prompt paths treat filename metadata as search hints.

IndexStatus: {"status":string,"ready":bool,"indexed_file_count":integer,"index_revision":string|null,"needs_reindex":bool}. No paths/raw index errors.

Server and API-only reloads require matching metadata for the resolved corpus root, embedding model and adapter version. Before loading embeddings or deserializing FAISS, the server verifies `index_snapshot_sha256` in `index.meta.json` against those settings, the revision and the contents of both `index.faiss` and `index.pkl`. An incomplete, unreadable, inconsistent or older unverified set requires a rebuild. Restore all three files together from a trusted source while the service is stopped. This check detects mixed backups. It cannot authenticate a backup or detect changes to documents at the same mount path.

Server Compose passes the configured host folder to the application as `LOCALRAG_CORPUS_BIND`. The index stores its path digest in `corpus_bind_sha256` and includes that field in the snapshot checksum. Changing, adding or removing this setting invalidates the previous index even though the container still reads `/data/documents`. The first Compose start with a pre-upgrade index rebuilds it once. Use an absolute host path.

Before opening the snapshot the server also reads one entry from the matched root directory. A missing, unreadable or non-directory root prevents reload and gives `build_failed` if it persists through the startup rebuild. An empty root gives `no_documents`. In both cases the server keeps the snapshot on disk, live returns 200 and readiness and authorized queries return 503. Restore the original corpus and restart to recover a valid revision.

In `server` and `api-only`, the indexer checks source metadata before embedding chunks. It excludes paths outside the corpus, traversal, redirects and non-file entries. If every chunk fails this check, the rebuild reports `build_failed` and keeps the previous snapshot. Relative and absolute paths to the same corpus file count once in `indexed_file_count`.

The indexer records the supported regular files selected by the current scan. It checks each path again before opening it. Every selected file must still have at least one accepted chunk before embedding. A generated filename header counts. If a directory or link replaces a selected file and either check detects it, the job fails with `operation_failed` and the index reports `build_failed`. The previous snapshot stays intact even if the remaining files are readable. Removing a document before the next scan still allows an intentional rebuild with fewer files.

After staging the new index and its checksum, the server reads one directory entry again and verifies the source paths in the finished FAISS store. They must still resolve to the same set of regular files admitted for embedding, with the size and modification time recorded before reading each file. If either check fails, the job reports `operation_failed`, the index reports `build_failed` and the previous files remain intact. Readiness and authorized queries return 503 until recovery.

After deserializing a trusted snapshot, the server checks that each source still names a regular file under the corpus root. A missing file, an invalid source or an I/O failure triggers a rebuild at startup. The server also rebuilds if the size or modification time is missing or has changed. These checks use filesystem metadata. They cannot detect edits that preserve both values or changes after the check. Rebuild explicitly after adding files or replacing data in place.

The server prepares new files on the index volume. It invalidates the previous metadata before replacing the live FAISS files and publishes the new metadata last. An explicit admin rebuild that finds no documents invalidates the old metadata. An automatic startup rebuild that finds no documents preserves it for recovery. On a save error the job reports `failed` with `operation_failed`. The current process reports `saved_failed`, `ready=false` and `needs_reindex=true`. The revision and file count still describe the previous in-memory index, if any. Queries return 503 until recovery. A failure during preparation leaves the previous snapshot on disk. A failure between replacements requires a rebuild or restoration of a complete backup.

In `server` and `api-only`, a rebuild stops if the server encounters an I/O error while listing a folder, identifying an entry as a file or directory, or checking a source path. This holds even if other files are readable. The server keeps the previous snapshot and file count. It cannot infer an empty corpus or publish a partial index from a failed scan.

Scan errors, loader exceptions for supported files and splitting exceptions all produce a `failed` job with `operation_failed`. The current process reports `build_failed`, `ready=false` and `needs_reindex=true`. Restore access or fix the file and rebuild. A restart can reload the previous snapshot if the metadata and sources still pass validation.

Job: {"job_id":string,"kind":"index_rebuild"|"model_pull"|"model_delete","status":"queued"|"running"|"succeeded"|"failed","created_at":UTC ISO string,"started_at":string|null,"finished_at":string|null,"request_id":string,"result":object|null,"error":ErrorDetail|null}. Pull/delete successful result {"model":string}; rebuild result IndexStatus. Jobs are process-memory only; restart loses ids and interrupts unfinished work; terminal records capped at 100, older records evicted. No automatic retries, persistence, cancellation, or progress estimate in MVP.

The interactive CLI prints a follow-up command for active jobs. Error hints can include commands to read the index, model catalog or roles. It retains explicit `--server`, `--config` and `--key-file` arguments, without reusing the submission request ID. Run it from the same directory if any path is relative.

The 202 receipt always describes the initial queued job, even if execution finishes immediately. Read the job by ID to obtain its current state. A terminal state includes both timestamps and either a result (succeeded) or a safe error (failed) carrying the original request ID. Once visible, that job no longer holds the administrative slot. A different operation can still cause a 409.

The server checks that the worker thread can start before it queues the first query or administrative operation. A worker start failure returns 500 `internal_error` and releases the slot. The next request cannot trigger the rejected work. A rejected submission creates no job, evicts no earlier result and emits no `admin_job_completed` event. A generic 500 or a lost response alone cannot establish where an operation failed. Check the original request ID and the current index or model inventory before resubmitting.

For a pull to succeed, Ollama's progress stream must end with `success` and a fresh inventory must contain the model. Deletion requires HTTP 200 from Ollama and a fresh inventory without the model. A failed or contradictory inventory check after acknowledgement yields `failed` with `dependency_unavailable` and `retryable=false`. The change may already have taken effect. Inspect the provider catalogue before resubmitting. The v1 list shows only configured names.

Safe config exposes mode, UI/auth/admin flags, default_model, allowed_models, queue/timeout/body/question/top_k limits, concurrent_queries=1, jobs_lifecycle="process_memory". It does not expose secret file path, hashes, keys, document/index absolute paths, Ollama URL, custom prompts, or environment.

PATCH config changes are process-local. Restart restores environment settings. On upgrade, plan for a one-time rebuild from the trusted corpus if the old index lacks corpus identity or the snapshot checksum. Local `web` can still read older compatible Web indexes.

## Tracking rejected requests

The HTTP boundary can respond before routing, including 400 for an invalid content length, 401 for missing credentials, 403 for insufficient rights, 404 for a disabled surface and 413 for a body above the limit. In those cases the application uses the fixed route label `pre_dispatch` for `http_request_completed`, `localrag_http_requests_total` and `localrag_http_request_duration_seconds`. Each rejection contributes one count. The duration ends at the rejection decision. Requests that reach routing use the existing route template or `unmatched`. Unrecognized HTTP methods are grouped as `OTHER`.

Find an event by its `correlation_id` using the response's `X-Request-ID`. The ID is absent from metric labels. Pre-dispatch events omit paths, query strings, cookies, credentials, request bodies and retrieval timings. Use a distinct, non-sensitive request ID. This covers responses generated by the application, excluding failures handled earlier by a proxy or the HTTP server.

In `server` and `api-only`, the Uvicorn access log uses the same method and route labels. For example, a query key requesting a job produces `GET pre_dispatch` with 403. An admin requesting an unknown job produces `GET /api/v1/jobs/{job_id}` with 404. The request line omits the job ID and query string. A response without a route context uses `unmatched`. The standard access format still includes the client address, HTTP version and status. Configure proxy logging separately.

## Tracking cancelled requests

If the ASGI request task is cancelled while waiting for a response, the observer records `http_request_cancelled` with `event_outcome=skipped`. No response status or class is present in this event. The request contributes once to the latency histogram and to `localrag_http_requests_total` with `status_class="cancelled"`. A 504 generated by the application still counts as a completed 5xx response.

Closing the client socket alone does not establish that the host cancelled the task. Use a distinct request ID and check the matching application event. A recorded response does not establish delivery to the disconnected client. Neither cancellation nor timeout frees an occupied inference slot immediately.

## Tracking jobs and queue load

Use the `job_id` from the 202 receipt to find the operation. For v1 jobs, `correlation_id` in structured logs is the original `request_id`. A later polling request has its own request ID. The rebuild, pull and associated provider calls carry the job ID. An `ollama_request_completed` success for a write means that the provider acknowledged it. The job still needs catalogue confirmation. For v1 pulls, `model_pull_completed` includes that check.

After publishing the terminal state and releasing the slot, the worker emits `admin_job_completed` with `job_id`, `correlation_id`, `job_kind`, `event_outcome` (success or failure), `duration_ms` from admission and, on failure, `error_code`. The event omits the job result and error text. A rejected request creates no job. The status endpoint remains authoritative if logging is delayed or fails. The counter `localrag_structured_log_failures_total` counts exceptions raised to the application while writing events. It cannot detect silent log loss.

When enabled, `GET /metrics` exposes the following gauges without request or job IDs.

| Metric | Meaning |
|---|---|
| `localrag_query_slot_occupied` | 1 while the single execution slot is reserved, including time before the worker starts. |
| `localrag_query_queue_depth` | Occupied waiting slots beyond the execution slot. Timed-out work keeps its reservation until the worker consumes it. |
| `localrag_query_queue_capacity` | Configured waiting limit. A value of zero still allows one executing request. |
| `localrag_model_pull_active` | One series for the current or last model, or `none` initially. For v1 the reservation covers transfer and catalogue confirmation. |

With the execution slot occupied and depth equal to capacity, the next query receives 429. These gauges describe admission and do not measure accelerator utilization.

## Diagnosing latency

Join the structured log records by `correlation_id` using a distinct request ID for each measurement. Query responses and Prometheus labels are unchanged.

- For `/api/v1/query` and `/api/ask`, the `http_request_completed` event can include `queue_wait_ns` from submission to worker start, `corpus_filter_ns` to prepare a view of permitted sources, and `retrieval_ns` for retrieval and ranking, including validation of vector hits. These are separate intervals in nanoseconds. A missing measurement means that stage was not observed by logging time. This can happen on admission failure or timeout.
- For `/api/generate`, the `ollama_request_completed` event identifies the `generation_phase` as `answer` or `language_repair`. Its `duration_ms` measures the local dependency call. Successful replies may include [Ollama usage fields](https://docs.ollama.com/api/usage) logged as `ollama_total_ns`, `ollama_load_ns`, `ollama_prompt_eval_ns`, `ollama_eval_ns`, `ollama_prompt_tokens`, `ollama_cached_prompt_tokens` and `ollama_output_tokens`. Only nonnegative signed 64-bit integers are recorded. Absent or malformed fields are omitted independently. A rejected generation supplies no usage data.
- For each call with a positive evaluation duration, divide `ollama_output_tokens * 1e9` by `ollama_eval_ns` for output tokens per second. Keep the two generation phases separate. The provider intervals overlap the local call duration. Do not add them to the total or interpret them as time to first token. Measure end-to-end latency at the client.

## Errors and concurrency

{"error":{"code":string,"message":safe string,"request_id":string,"retryable":bool}}.
400 invalid_request; 401 unauthorized; 403 forbidden/model_forbidden/model_changes_disabled; 404 not_found; 409 operation_conflict; 413 body_too_large; 422 validation_error; 429 queue_full; 503 index_not_ready/model_unavailable/dependency_unavailable; 504 query_timeout; 500 internal_error.

An authorized query rejected with 503 `index_not_ready` may include the response header `X-LocalRAG-Index-Status`. During startup it reports `loading`. Once startup finishes, the index check can report `loading`, `indexing`, `no_documents`, `build_failed` or `saved_failed`. A changed file in the selected passages yields `changes_detected`. The header is absent during shutdown, on a missing or invalid source path after ranking, on authentication errors and on public health responses. The four JSON error fields stay the same. The CLI uses local guidance for a single recognized value and otherwise suggests `localrag index status`.

Single inference executor, bounded waiting queue. Timed-out/disconnected requests that are still executing keep their slot until the synchronous operation actually ends. Expired queued work is skipped. Health runs independently of inference and index loading. Readiness uses background-refreshed dependency availability and current index status. Startup index bootstrap is background work, so liveness responds during loading.

`LOCALRAG_QUERY_TIMEOUT_SECONDS` sets one deadline per admitted question (1–3600 seconds, default 300). The worker passes the time remaining after queueing and retrieval as the HTTP timeout for Ollama generation. A language correction uses the remaining time after the first response. Once the deadline expires or the waiting ASGI task is cancelled, the worker skips any subsequent generation. The HTTP timeout limits socket waits. It does not guarantee immediate cancellation of an existing operation.

Caller cancellation marks queued work abandoned. Actual HTTP disconnect detection depends on the ASGI host. Abandoned queued items retain admission until worker consumption, which also bounds the executor's physical pending queue. Graceful shutdown waits for executing synchronous work before opening fresh slots on a subsequent lifespan.

The monitor waits 15 seconds between inventory checks. A successful sample expires at 60 seconds. A failed check or an inventory without the default model clears readiness immediately, including checks from authenticated requests. When checks overlap, a late result cannot replace the published result of a check started later. The health routes never trigger an inventory request.

When shutdown begins, readiness becomes false and new valid queries reaching the runtime return 503 `index_not_ready` before queue admission. A new ASGI lifespan in the same process requires a fresh inventory check. Neither the previous inventory nor late results from checks started before the restart can establish readiness.

Index rebuilds, model changes and configuration updates mutually exclude one another and all admitted queries. A busy server rejects conflicting work with 409 `operation_conflict`, `retryable=true` and no new job. When model changes are enabled, deletion of the default or embedding model returns the same status and code with `retryable=false`. The CLI preserves the distinction in JSON, exits with code 4 in either case and never resubmits automatically. An explicit boolean `false` also suppresses the retry hint for 429, 503 and 504 without changing exit code 5. Changes to the index root or embedding model require operator configuration, restart and rebuild.
