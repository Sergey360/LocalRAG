# Web-v2 evaluation and manual quality gate

This Web HTML collector supports benchmark contracts `1.0.0` and `1.1.0`. The report schema is
`localrag.web-eval.v2`, review schema `localrag.web-eval-review.v2`, protocol
`web-html`. Server API/runtime versions are unchanged. Server JSON reports and
legacy reports cannot qualify this gate, even when their aggregate rates are1.0.

The default dataset 2.0.0 keeps RAG-030 unresolved. The separate
[3.0.0 draft](benchmark-v2-contract.md#edition-question-in-dataset-300) asks
about the edition. Both require independent review of all 30 cases.
Qualification fails before creating an HTTP
session while approval is pending. A real model run needs an authorized resource
window. See [the frozen foundation](benchmark-v2-contract.md).

## Independent runtime inputs

The external expected binding is a strict JSON object with exactly these fields:

| Field | Required value/type |
| --- | --- |
| schema_version | `localrag.web-runtime-binding.v1` |
| candidate | exact lowercase40hex Git SHA, independently supplied with `--candidate` |
| model | exact tag the Web form can select, matching `[A-Za-z0-9._:/-]+` in full. Default for new installations is `gemma4:12b-it-qat` |
| model_sha256 | lowercase64hex digest of the measured model artifact |
| corpus_sha256 | lowercase64hex digest of the measured corpus inventory |
| index_revision | nonempty exact index revision |
| index_policy_sha256 | lowercase64hex digest of the measured index/retrieval policy |

An operator must measure and retain the model/corpus/policy inventory used to
derive these digests. A tag is not a model digest. The checker compares the
expected file, report and captured runtime declarations; it does not inspect an
index or model itself. Hashes and declarations are not signed attestation or proof
of factual truth, source reading, or honest instrumentation.

Before and after collection, `GET /api/meta` must carry the canonical binding
digest in `web_eval_binding_sha256`, the same `index_revision` and the expected
candidate in `app_release`. The checker still accepts the original full
`web_eval_binding` object by itself. Every `POST /api/ask` must supply these
three evidence headers in addition to the request ID.

- `X-LocalRAG-Web-Eval-Binding-SHA256`: SHA256 of canonical UTF-8 binding JSON
  (sorted keys, compact separators, ensure_ascii=False, allow_nan=False).
- `X-LocalRAG-Index-Revision`: the expected exact revision.
- `X-LocalRAG-Evidence-Truncated`: exactly `false`.

### Local Web acceptance on Docker Desktop

Use [web_acceptance.py](../../scripts/web_acceptance.py) only in a dedicated,
single-process container with an approved local Ollama tag, its digest available
in the inventory, a local embedding model and a fixed, read-only directory of
PDF/TXT files without subdirectories. Keep the model store read-only as well.
Use the Web image with fresh settings. Mount the candidate's `scripts/` at
`/app/scripts`, the corpus at `/corpus` and the prepared embedding cache at
`$HF_HOME`, all read-only. Set `OLLAMA_BASE_URL` to the approved service on
the isolated network. Leave `HOST_DOCS_PATH` and the model API settings unset.
For a corpus containing scans, build and run with `LOCALRAG_PDF_OCR=1`
on both Web and Server. Keep this setting with the index record.
The image's normal health check targets port 7860. For this disposable
container, use `--no-healthcheck` and check `/api/health` on port 7862.
Do not publish a port. Use the actual commit and Docker image ID, with the
`sha256:` prefix removed from the ID.

```sh
cd /app
APP_RELEASE="$CANDIDATE_SHA" LLM_MODEL="$MODEL" LOCALRAG_DOCS_ROOT=/corpus \
  MAX_CONTEXT_DISPLAY_CHARS=8192 python -m scripts.web_acceptance \
  --model "$MODEL" --image-sha256 "$IMAGE_ID" --topk 6
```

The operator starts this command in place of the ordinary Web process. It
creates one temporary index, rejects missing model digests and limits HTTP to
`127.0.0.1:7862`, with just health, metadata, model list and ask. Use that exact
base URL with the collector. Run it from the candidate checkout in a separate
container with `--network container:<acceptance-container>` so it can reach
loopback and read `eval/benchmarks/`, including the 2.0.0 parent. Give only
the collector access to the private review inputs and a writable report
directory. The settings are `archivist`, `balanced`, `ru` and the specified top-k. The optional model APIs remain available in ordinary Web
and Server. This local command requires a measurable Ollama artifact and local
embeddings. A remote catalogue name alone does not establish a model digest.

Compare the binding printed at startup with the independent operator inputs.
Record the fresh index revision for this run. The corpus digest covers the sorted
list of `{file, sha256}` pairs. The policy digest covers the resolved prompt,
generation, repair, retrieval settings and embedding configuration. Startup
declarations do not independently verify the supplied commit or image ID.

For each answer the same search supplies the ordinary excerpts and the private
in-memory records. The form uses canonical source labels for collection. The
private records are never sent as a second payload or written to Web history.
The collector's separate report still contains the visible answers and excerpts.
Keep it private. Stopping this process retires its temporary index. The
ordinary Web entry point and Server v1 expose no acceptance controls.

Missing or stale fields stop qualification and
the saved partial report records `runtime_attestation="unavailable"`, an error and
`complete=false`. A missing truncation declaration is treated as potentially
truncated. No fallback fills identities from CLI defaults or filenames.

Use the final base URL. Web-v2 does not follow redirects on health, metadata,
model inventory or answer requests. Readiness requires HTTP 200, JSON booleans `ok` and
`index.ready` both set to true, a status of `ready_loaded` or `ready_ask`
and an integer document count of at least `max(1, --min-documents)`.
The health response must be UTF-8 JSON with unique keys and finite numbers.
An unsuccessful or malformed health payload stops collection before the
first question.

For qualification, the collector compares the ready response's `app` object,
when present, with the first `/api/meta` response. A binding reported by
`app` must match the independent binding. Both metadata responses still
require that binding. The collector and offline checker compare the two
metadata snapshots even if all 30 answers and their review agree.

The same stable fields must be present with matching nonblank string values
across these observations. They are `service_name`, `app_env`, `app_instance_id`,
`app_release`, `version`, `build_date_utc`, `embedding_model`, `default_model`
and `docs_path`. Fields absent throughout provide no evidence. Windows drive
and UNC paths compare without regard to case or slash direction. POSIX paths
retain case. The configured default may differ from the requested model.
Changes in `embedding_runtime` during loading are allowed.

When Web reports `model_apis`, both `answer` and `embedding` must stay
the same across observations. Each value is the host with its optional
port, or an empty string for local processing. Older versions can omit
the object throughout. Matching hosts alone do not identify the model
revision or the service behind a proxy.

### Matching Web requests to the log

For qualification, the collector sends `X-Request-ID: web-eval-<run_id>-<step>`
and `Cache-Control: no-cache, no-store`. Use the report's `run_id` and the
following steps to find the corresponding `correlation_id` in the Web log.

| Step | Request |
| --- | --- |
| `health-1`, `health-2`, … | Each attempt to read `GET /api/health`, starting at 1 |
| `meta-before` | First `GET /api/meta` |
| `models` | `GET /api/models/data` |
| `ask-1` through `ask-30` | `POST /api/ask` in the seed's original order |
| `meta-after` | Final `GET /api/meta` |

Check the method, route and status in each `http_request_completed` event.
For each successful question, match the ID to `rag_query_completed` as well.
The ID contains no question text. Normal Web responses on these routes send
`Cache-Control: no-store`. Proxies must pass through the ID returned by the
application without generating or rewriting it.

Before using any HTTP 200 response, including a health response that still
reports loading, the collector requires exactly one matching `X-Request-ID`.
A missing, repeated or different ID stops collection. A rejected answer is
omitted without retry. If the last metadata response repeats the first ID,
the report keeps the answers and lacks a final snapshot. It stays incomplete.

The report does not store the echoed IDs. An offline check cannot repeat this
comparison or exclude a proxy attaching a fresh ID to an old body. Confirm the
actual model and retrieval separately. Diagnostics do not require this echo.

### Checking the selected Web model

After verifying the first metadata response, qualification reads
`GET /api/models/data` once with a fresh `X-Request-ID` and
`Cache-Control: no-cache, no-store`. The response must return HTTP 200,
echo that ID and contain an unambiguous UTF-8 JSON object with `ok=true`.
The `installed` list must have unique, nonblank names without surrounding
whitespace. The requested name must be valid for the Web form and match an
installed name exactly, including case. A recommendation alone is insufficient.

If the inventory check fails, the collector sends no questions and records
all 30 cases as omitted. An installed model can be selected explicitly even
when another model is the default. The [release smoke](../../RELEASE.md#release-smoke-checklist)
also requires the expected model to be the default.

Each question from the collector or the smoke command includes `require_selected_model=1`
with the selected name. If the model disappears after the inventory check, the
current Web handler stops before retrieval and returns a form error. Qualification
stops on that question and retains the preceding responses. Diagnostics send
the same selection flag but skip the inventory check. Older servers can ignore
the flag. The independent evidence requirements still apply.

The offline checker applies the same name rule to the independently supplied
binding. For example, `registry.example:5000/org/Test_1.2:tag-a` is valid.
A space, even at the end, invalidates the tag. The checker rejects that name
even if both metadata snapshots, all 30 responses and the review have matching
hashes. The release smoke also checks the bound name before its first request.

Keep the installed models stable. An inventory entry cannot establish which
model handled a question or verify the independently measured model hash.
The report stores the two metadata responses, omitting health and inventory
payloads. An offline check cannot replay those checks or rule out a change between reads.
An instance label can also be reused across processes. Independently confirm
the application and retrieval used for each answer.

### Startup and incomplete requests

The collector limits each health request timeout and polling delay to the
remaining startup wait. A response can arrive late because the HTTP timeout
applies to individual I/O waits. Readiness must be confirmed strictly before
the deadline. On expiry the report stays incomplete and all questions are
listed as omitted.

Both metadata responses and every answer must return HTTP 200. A redirect,
partial response (206) or failed request leaves the report incomplete. The
collector keeps earlier rows, records a local error in `collection_errors`
and omits the transport exception text. If the final metadata check fails,
all 30 rows may be present while `complete` remains false. An offline review
cannot establish whether an older collector followed redirects.

### Reading the Web answer

The form may return HTTP 200 for a failed question. The collector, offline
checker and release smoke use the same [HTML parser](../../scripts/web_response.py).
They require exactly one nonempty `textarea` with `id="answer"` and reject
the `error` class. Attribute order and quoting may vary. Duplicate attributes,
incomplete fields and unescaped nested markup in answer or source fields
invalidate the fragment. Text inside scripts, styles and comments supplies
neither an answer nor a source. The parser unescapes each field once and trims
the answer. The smoke checks only this answer for its expected text.

After matching the request ID, the collector checks the binding, revision and
truncation headers before parsing or recording a qualification answer.
If these checks or the HTML checks fail, the
collector stops without retaining that answer, its source text or its headers.
The attempted case and all later cases stay in `omitted_case_ids`. Only rows
with saved answers enter `executed_case_ids`. The report retains the failure
reason and any indication of truncation. An explicit diagnostic collection
may lack binding headers and remains ineligible for qualification.

Web v2 accepts an integer `--topk` from 1 to 50. The collector defaults to 6
and checks the value before loading the benchmark or opening a session. Each
nonblank PRE counts once, including repeated filenames and filename metadata.
If the count exceeds the requested limit, collection stops before saving the
row. Earlier rows remain intact.

Pass the same independently recorded limit to the offline checker. The checker
counts the blocks again from the raw HTML. Without `--topk`, it enforces only
the ceiling of 50. The v2 report stores a policy digest and omits the request
value, so the checker cannot recover a smaller limit or prove what was sent.

### Preserving collected reports

Use a private directory and a fresh `--output` for each Web collection,
including `--diagnostic` and `--legacy-diagnostic`. The default is
`temp/model_eval_<timestamp>_<id>.json`. An occupied path stops the CLI with
`report_output_exists` before it opens a session or loads the in-process app.

If another writer saves a report there during collection, the CLI preserves
that file and exits 1 with `report_output_conflict`. Read `recovery_file` as
a generated filename in the same directory. Check the new JSON for the run
identity, errors and omissions before any review. A saved report can describe
a partial collection. Keep the original bytes for the report hash.

Publication uses an exclusive rename on Windows and a hard link on POSIX.
If publication fails, including on storage without hard links, check
`report_write_failed` for a recovery filename. The collector never retries
with an overwrite. Failed serialization may leave no report.

## Collection and review sequence

1. Obtain independent review of all 30 cases in dataset 3.0.0. Check the six
   private packet files against its manifest. Keep dataset 2.0.0 and all
   historical results separate. The example commands below require approval.
2. Obtain separate resource authorization; verify the exact candidate, live
   runtime bindings, stable corpus/index and measured model. Keep the normal Web
   release smoke as a separate exact-candidate acceptance condition.
3. In an environment with Requests, collect one exact model per Web-v2 report.
   Record the approved source limit separately and set `LOCALRAG_WEB_EVAL_TOPK`
   to that value before collection. For a run with a limit of six, use
   `export LOCALRAG_WEB_EVAL_TOPK=6`. Keep that value with the run record for
   review and CI. Supply private files and the final address separately.

```sh
python scripts/model_eval.py --base-url "$LOCALRAG_EVAL_BASE_URL" \
  --seed-file eval/benchmarks/rag_eval_extended.v3.json \
  --benchmark-manifest eval/benchmarks/rag_eval_extended.v3.manifest.json \
  --source-packet-dir "$LOCALRAG_WEB_SOURCE_PACKET_DIR" \
  --runtime-binding "$LOCALRAG_WEB_RUNTIME_BINDING" --candidate "$CANDIDATE_SHA" \
  --models gemma4:12b-it-qat --topk "$LOCALRAG_WEB_EVAL_TOPK" --output "$LOCALRAG_WEB_EVAL_REPORT"
```

4. A named independent reviewer reads **all thirty whole answers**, including
   every extra assertion, against actual PDF pages/TXT lines. Create the review
   described below only for that exact raw report and answers. A new collection
   has a new run ID/latencies/bytes and requires a new bound review.
5. Run the stdlib-only checker. The three thresholds are fixed at finite1.0;
   lowering them or supplying NaN/inf is rejected by argparse.

```sh
python scripts/assert_eval_gate.py --report "$LOCALRAG_WEB_EVAL_REPORT" \
  --seed-file eval/benchmarks/rag_eval_extended.v3.json \
  --benchmark-manifest eval/benchmarks/rag_eval_extended.v3.manifest.json \
  --review "$LOCALRAG_WEB_EVAL_REVIEW" --runtime-binding "$LOCALRAG_WEB_RUNTIME_BINDING" \
  --source-packet-dir "$LOCALRAG_WEB_SOURCE_PACKET_DIR" --candidate "$CANDIDATE_SHA" \
  --model gemma4:12b-it-qat --topk "$LOCALRAG_WEB_EVAL_TOPK" --min-strict 1.0 --min-loose 1.0 --min-hit-ratio 1.0
```

Compare the checker output with the independent run record. `candidate` is
the expected commit SHA. `binding_sha256` covers the canonical binding JSON.
`model_sha256` identifies the model artifact in that binding. Compare the
output `benchmark` fields `seed_sha256`, `manifest_sha256` and
`source_packet_sha256` with the approved inputs and the Server result.
`report_sha256` and `review_sha256` cover the exact bytes read for each file.
Keep those files private. The result includes `topk` and `topk_explicit`.
Omitting the flag yields `50` and `false` on success. That result cannot
confirm the recorded limit for release, even if the run used 50. An explicit
limit checks the saved HTML. Only evidence from the runtime can establish
which limit the search actually used.

Successful collection means evidence was collected, never factual quality passed.
Only the strict checker with approved source preflight and all30 manual passed
reviews can print `quality: passed`. Current real inputs cannot satisfy that gate.

### Checking the same Web target before release

The [release smoke](../../RELEASE.md#release-smoke-checklist) accepts the
successful checker output with `--web-gate-result`. Pass the same
`--runtime-binding`, `--candidate`, `--topk` and model (`--expected-model`).
The command reads both files once. A missing input, unsuccessful or incomplete
result, implicit limit, or mismatch stops it before any HTTP request. The
checker must run first. Its JSON alone cannot prove a review took place.

The smoke compares the binding digest and revision (or the legacy full
binding) in `/api/meta` with that input before
the question and again after the answer. If health also reports a binding, it
must agree. The question uses the release collection defaults for role, style
and language (`archivist`, `balanced`, `ru`) and the explicit search limit.
The answer must carry the binding hash, index revision and explicit
nontruncation header from the Web v2 protocol. The smoke also parses the
returned HTML with the Web v2 collector's source rules. It requires between
one and `--topk` nonblank PRE blocks. Each needs a canonical first-line
header. Repeated passages from one file and filename records count separately.
For example, seven blocks fail at a recorded limit of six even if all three
headers match. A failure at `ask` ends the check before `meta_after` without
repeating the question or logging the sources.

On success, verify `ok=true`, all five request IDs and the `web_gate` fields
in the log. The result digest covers the exact bytes read, while the binding
digest covers canonical JSON. The smoke has no expected filename for the
control question. Matching a passage to an expected document and reviewing
the answer remain part of the 30-case quality check.

This compares declarations. Operators still need to verify the running build
and actual retrieval. An ordinary four-request diagnostic has no `web_gate`
record and cannot satisfy this release check.

## Exact report schema

Top-level fields are exactly `schema_version`, `protocol`, `collection`, `run_id`,
`benchmark`, `binding`, `runtime_pre`, `runtime_post`, `ordered_case_ids`,
`selected_case_ids`, `executed_case_ids`, `omitted_case_ids`, `cases`, `summary`,
`complete`, `truncated`, `factual_status`, `runtime_attestation`, `collection_errors`.
Qualification requires collection=`qualification`, complete=true, truncated=false,
factual_status=`unknown`, runtime_attestation=`verified`, no collection errors,
all30 ordered IDs in every coverage array and no omissions. Partial/error reports
are retained but rejected. Report bytes are bound externally by the review's hash;
there is no self-referential report hash.

`benchmark` contains exact raw `seed_sha256`, `manifest_sha256`,
`source_packet_sha256`, `contract_version`, `matcher_version`. `binding` is the
object above. Runtime snapshots contain `body_base64`, raw-byte `sha256`, integer
`status_code`200. JSON runtime bodies are strictly decoded and reparsed. Duplicate
keys and nonfinite numbers anywhere are rejected.

Each case row has exactly `id`, `question`, `response`, `answer`, `contexts`,
`source_files`, `bounded`, `latency_ms`. Response snapshots add `binding_sha256`,
`index_revision`, boolean `truncated` to the three byte-snapshot fields. UTF-8
response bytes are retained in full, without the old first-three-context limit.
`answer` and each context are `{text, sha256}` using the exact decoded/HTML-unescaped
derived text's UTF-8 hash. The parser collects every nonblank PRE block in
order, including blocks with ordinary HTML attributes. It preserves leading
and trailing whitespace in each context. A blank or indented first line cannot
promote a later line to a source header. The private `data-localrag-*` record
format requires its own consumer and is rejected here. Source filenames are
parsed only from the **complete first line of each PRE block**:
`[source: literal-filename | metadata]`. Subsequent document-body lines, including
quoted `[source: ...]` text, never add source identities. The filename is a literal
basename, without paths or aliases. A passage requires `page N`, `line N` or
`lines N-M`. Page and line fields may occur together in that order. Numbers
must be positive and ranges ordered. A synthetic header uses only
`filename metadata`. Adding a page or line to it invalidates the response.

Use `[source: report.txt | lines 2-4]` for TXT. For PDF use a physical page,
optionally followed by lines on that page, such as
`[source: report.pdf | page 7 | lines 2-4]`. The collector and the offline
checker reject a page on TXT or lines without a page on PDF with
`source_locator_mismatch`. The bound smoke check applies the same rule to every
block. Only the extension check ignores case.

Header delimiters, spaces and the lowercase `source:` marker are canonical
machine syntax. Trailing text, duplicate
fields, two headers on one line, localized labels or legacy `[display-path | ...]`
headers fail closed. All body text remains in the raw/context snapshots.

The built-in Web form keeps each display label and passage together from retrieval
through rendering. A literal `\n---\n` and a quoted header inside a document stay
in the same PRE block. The form can shorten the last passage or omit further
passages to fit the preview limit. The notice appears outside the PRE blocks.
Legacy Web extensions returning only an answer and a joined context string still
use delimiter splitting. Their output has no reliable passage boundaries.

The ordinary preview uses human-readable labels and has no proof of completeness.
Web v2 still requires independent runtime binding and complete source records
from the same retrieval. Never reconstruct those records from a preview or treat
the absence of a visible notice as the required truncation declaration.

The checker reparses the raw response, verifies every derived snapshot/hash and
question/ID, and reruns the frozen shared matcher. `bounded` is its exact result,
including whole_answer_factual_accuracy=`unknown`. Strict requires all mandatory
fact groups and an exact literal filename; loose requires a fact hit and source;
hit ratio is per mandatory group. Unknown is never removed from denominator30.

`summary` has exactly numeric `total`, `strict_passed`, `loose_passed`,
`strict_pass_rate`, `loose_pass_rate`, `avg_answer_hit_ratio`, `avg_latency_ms`.
Counts and case latency are nonnegative integers, never booleans or strings.
Rates/means are finite numbers and recomputed without rounding from all rows.
Every case/fact must pass1.0; aggregate claims alone have no authority. Optional
`--max-latency-ms` only adds a bound and cannot relax quality.

### Text from an expected document

Collection preserves all valid blocks and the shared matcher counts literal
filenames. For qualification, at least one matching PRE block in each answer
must contain a passage. The checker reads the original HTML and requires a
page or line header followed by nonblank text in that same block.

If the matching blocks contain only headers, whitespace or `filename metadata`,
the checker reports `expected_source_without_content`. A quoted header inside
another document supplies no text for the expected file. A later passage
from the expected file counts. If no filename matches, the shared matcher
still fails. The reviewer must check the meaning of the text.

## Exact manual review schema

Top-level fields: `schema_version`, `report_sha256` (raw report file bytes),
`run_id`, `benchmark` (same identity object), `binding_sha256` (canonical binding),
`reviewer` (nonempty name), `cases` (all30 in original order).

Each manual case has exactly `id`, `answer_sha256`, `verdict`,
`whole_answer_checked`, `unsupported_assertions`, `note`, `evidence`.
Qualification requires verdict=`passed`, whole_answer_checked=true, a nonempty
whole-answer review note and an empty unsupported_assertions array. A bounded hit
with an unsupported transport/author/sole-author claim is not a factual pass.
Pending/failed/unknown/missing review cannot be converted to aggregate success.

Each nonempty evidence array contains objects with exactly `source_id`,
`source_sha256`, `physical_page`, `line_range`, `printed_page`, `note`. Source ID
and digest must identify an allowed source in the frozen manifest for that case.
PDF: positive integer **physical1-based page**, line_range=null. TXT:
physical_page=null, positive ordered `[start,end]` lines. Printed page is null or
nonempty text, distinct from physical page. A nonempty locator note describes the
read evidence and its whole-answer relevance. Invented TXT lines cannot stand in
for a PDF title page. This checks structured attestation, not whether a reviewer
actually read the material; independent review remains essential.

## Diagnostics, history and CI

`--diagnostic` explicitly allows nonqualifying v2 HTTP collection despite source
approval/runtime gaps. It still consumes model resources if used against a live
server and needs separate authorization. It never passes the checker. A missing
binding remains null/unavailable or diagnostic_unverified. `--legacy-diagnostic`
retains the old HTTP/inprocess collection path with qualification=false; inprocess
loads FastAPI/TestClient only when selected. Do not relabel legacy outputs as v2.
Checker `--inspect-historical` is inspection only and always exits1. Original files,
historical hashes/reviews and RAG-002/tiny negative evidence are preserved.

CI `quality_gate_live` stays **manual/allow_failure** and requires the recorded
`LOCALRAG_WEB_EVAL_TOPK` with the report, review and `CI_COMMIT_SHA`. A missing
or invalid limit stops the job before the live smoke. The job checks saved
evidence without collecting another set of 30 answers. The live
`release_check.py` smoke consumes `temp/web-v2-gate-result.json` and sends
one question only after the target checks above. It requires
`LOCALRAG_EVAL_BASE_URL` and explicit
`LOCALRAG_WEB_EXPECTED_DOCS_PATH`, on the independently verified candidate. Trigger
the job only in a separately authorized live smoke/resource window. The current
provisional benchmark fails before that smoke step. Required artifact inputs are
the four readable paths shown above (report/review/binding/packet directory);
operator provisioning must make them accessible inside the job.
The job has no private source paths or keys in tracked configuration and uploads
only the checker result, not books or private answer packets. The normal pytest
pipelines remain unchanged. Pipeline green with an unrun/failed optional quality
job is not evidence of quality. Require the actual successful exact-SHA gate and
accepted manual evidence before the separately managed release process. Runtime
smoke, Server qualification, CI execution and production deployment remain
separate acceptance steps; none is claimed here.
