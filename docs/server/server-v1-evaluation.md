# Server API v1 evaluation with benchmark v2

`scripts/server_eval.py` is a stdlib-only, read-only evaluator. Explicit
`run-v2` and `check-quality-v2` commands use the frozen
[benchmark contract](benchmark-v2-contract.md). **Runtime remains API v1**:
`/health/live`, `/health/ready`, `/api/v1/index`, `/api/v1/models`,
`/api/v1/roles`, `/api/v1/query`. No legacy Web endpoint is used. This adapter
does not change backend, model defaults, Web scripts, RELEASE.md or CI.

The default 2.0.0 dataset keeps RAG-030 unresolved. The separate
[3.0.0 draft](benchmark-v2-contract.md#edition-question-in-dataset-300) asks
about the edition. Both require independent review of all 30 cases.
Qualification is blocked **before key loading
or network-client construction**. Source preparation, bytes/hashes, unit tests
and diagnostic collection do not approve model quality or authorize a 9B run.

## Distinct protocols and entry points

| Artifact | Schema |
| --- | --- |
| Server report | `localrag.server-eval.v2` |
| Server human review | `localrag.server-eval-review.v2` |
| Offline Server decision | `localrag.server-quality-check.v2` |
| Operator corpus/model declaration | `localrag.server-eval-corpus.v1` |

Web protocols and old Server v1 reports/reviews are not accepted as these v2
protocols. Old `run` / `check-quality` require explicit `--historical` and label
console/report results nonqualifying. Their original v1 semantics/raw files
remain historical; internal legacy helpers support historical regression
fixtures only. A historical pass is never v2 qualification. For example:

```sh
python scripts/server_eval.py check-quality --historical --report temp/old-report.json --review-file temp/old-review.json --seed-file eval/rag_eval_extended.json --model <historical-model>
```

No command in this guide was run against a model/stand by this implementation.
Any future inference needs the coordinator's separate resource authorization.

### Recovery check

The separate `check-restored` command uses [a private control file](linux-nas.ru.md#контрольный-запрос-после-восстановления).
It takes `--base-url`, `--control-file`, `--key-file` and an optional `--timeout`
in seconds (360 by default, at most 3600). Use a dedicated query key for the
verified host. The control file is a UTF-8 JSON object of at most 65,536 bytes.
Keep the file outside the repository. No benchmark or review file is read.

For rollback, record the SHA-256 of the control file **before** the update in
the protected backup inventory. Pass that independent value as
`--control-sha256` (64 lowercase hexadecimal digits). The checker hashes the
same bytes it parsed. A valid file with a different digest stops at `settings`
with `control_sha256_mismatch` before key access or HTTP. Even a change in line
endings changes the digest. Recomputing the expected value at recovery time
would defeat the comparison.

The successful path is live, ready, index, models, roles, query and a second
index read. A failed check ends the run immediately. The command matches the
configured default model, role, language and saved index revision. Both index
reads require `ready_loaded`, the saved file count and no pending reindex.
The answer and the excerpt tests are separate, case-sensitive substring tests.
The excerpt must occur in extracted text at the exact saved path.

The JSON summary records the step, local request IDs, success or an error code,
and `qualification_eligible=false`. On success, compare `control_sha256` with
the saved digest and require `control_sha256_verified=true` for rollback.
For compatibility, a call without the option still checks the service and
returns `control_sha256_verified=false` on success.
Exit codes are 0 for a match, 1 for a failed
check and 2 for invalid arguments. This check neither authenticates the backup
nor verifies the whole profile, the model digest or the accuracy of the answer.
Complete the independent service, source and quality checks before release.

## Required inputs and purpose

Both new commands require `--benchmark-manifest`, `--source-packet-dir`,
`--corpus-inventory`, `--model`, `--candidate-ref`. Seed defaults to the separate
`eval/benchmarks/rag_eval_extended.v2.json`; supply `--seed-file` explicitly for
another reviewed immutable version. For the proposed release, use the same
dataset and manifest for both Server commands and the Web v2 commands.
The contract requires all 30 cases in their original order.

### Run and review on a PC

Use PowerShell from the project root after source approval and authorization
for the model run. Set `$CandidateSha`, `$Model` and `$IndexRevision` from the
approved build, installed model and current Server index. Supply `$PacketDir`
and `$CorpusInventory` as private paths. `$ServerUrl` must point to the Server
API, even when Web runs on the same PC. `$QueryKeyFile` holds the query key.
The example uses a limit of six sources and a new file under `temp/`.

```powershell
$Common = @(
    '--seed-file', 'eval/benchmarks/rag_eval_extended.v3.json',
    '--benchmark-manifest', 'eval/benchmarks/rag_eval_extended.v3.manifest.json',
    '--source-packet-dir', $PacketDir, '--corpus-inventory', $CorpusInventory,
    '--model', $Model, '--candidate-ref', $CandidateSha,
    '--index-revision', $IndexRevision, '--top-k', '6'
)
$Report = "temp/server-$([guid]::NewGuid()).json"
python scripts/server_eval.py run-v2 @Common --base-url $ServerUrl --key-file $QueryKeyFile `
    --evidence-kind real_model --require-full --timeout 360 --output $Report
if ($LASTEXITCODE -ne 0) { throw 'Stop and inspect the Server collection result.' }
```

Keep the original report. After a named reviewer checks every answer against
the sources, set `$ReviewFile` to their review of that exact report. Reuse
`$Common` and `$Report` in the same shell for this offline step.

```powershell
python scripts/server_eval.py check-quality-v2 @Common --report $Report --review-file $ReviewFile
```

`run-v2` defaults to qualification-purpose collection. It requires a source
preflight approval, `--evidence-kind real_model`, full 30-case selection, and
`--index-revision`. It refuses incomplete source approval before requests.
Even a successful collection is `collected_pending_manual_review`, not a quality
pass. `real_model` and exact candidate SHA are operator declarations: API v1 has
no remote build/model/corpus attestation endpoint.

`--diagnostic` explicitly permits nonqualifying collection with current source
blockers. `--case-id` may select an ordered subset; duplicate/unknown IDs fail.
Successful diagnostic collection exits **3** and says `diagnostic_collected`,
`qualification_eligible=false`, factual unknown. It never becomes quality
evidence by editing a summary or attaching passing review verdicts.
`--require-full` rejects a diagnostic subset; qualification always requires 30.

Role/language/top-k defaults are archivist/ru/6; role_style is balanced.
`--model` is always explicit, and no resource/model selection is implicit.
The checker requires the same expected role/language/top-k, exact candidate,
model, corpus declaration and index revision. Product model defaults remain
unchanged; a test-only tiny profile does not qualify the default 9B model.

### Before the first question

Use the API v1 role ID exactly as listed. The first character must be a
lowercase ASCII letter or digit. The remaining characters may also include
`-` and `_`. The limit is 64 characters. This applies to the collector and
the offline v2 checker. Benchmark case IDs follow their own format.

The collector checks liveness and readiness, then the index, model and role
lists. It sends `Cache-Control: no-cache, no-store` on GET requests. Each
response must return exactly one `X-Request-ID` matching that request.
A missing, repeated or different ID stops the v2 run with exit code 2 and
`request_id_mismatch`. During preflight this leaves every question unattempted.

Model names and role IDs must be unique within their respective lists. Every availability
flag must be a JSON boolean and the requested model must be available.
The selected role must exist. The response must list the requested language
and `balanced` as exact entries in the `languages` and `styles` string arrays.
A failure at one of these steps records `index_not_ready`, `model_not_ready`
or `role_not_ready` and leaves the questions unattempted.

## Corpus/model declaration

The operator supplies a strictly typed JSON inventory. Shape example only
(incomplete files/placeholders below cannot qualify):

```json
{
  "schema_version": "localrag.server-eval-corpus.v1",
  "model": "<exact-selected-model>",
  "model_digest": "<actual-64-character-lowercase-SHA256>",
  "embedding_model": "<actual-embedding-model-identity>",
  "embedding_digest": "<actual-64-character-lowercase-SHA256>",
  "files": [
    {"file": "Айболит.txt", "sha256": "<actual-file-SHA256>", "bytes": 8820}
  ],
  "attestation": {"kind": "operator_declared", "reviewer": "<actual-operator>"}
}
```

List the entire corpus, including documents outside the benchmark. Each entry
requires a unique literal filename, its SHA-256 and a positive byte count.
The inventory uses filenames without directory components. The evaluator checks
the required names and hashes against the manifest. Supply model and embedding
digests measured from the artifacts. The operator must independently verify the
running corpus, model, candidate and available resources.

Reports bind the inventory's exact raw input hash and canonical parsed snapshot.
The offline checker reloads the expected inventory. Changing bytes invalidates
that binding, even if the parsed JSON is unchanged.

### Checking sources against the inventory

`run-v2` and `check-quality-v2` use the same checks for every returned source,
including extra results and synthetic filename headers. The API returns relative
paths. A reference to `books/report.txt` requires the exact entry `report.txt`.
Repeated chunks from that path are allowed. A second path such as
`archive/report.txt` makes the name ambiguous even across different questions.
Each report starts with a new set of observed paths.

Check the location of each passage, including additional hits. A TXT passage
has no page. PDF line numbers restart on every page, so a line range needs a
page number. A page alone is valid. When all three fields are null, the
location is unknown. The checker leaves it unknown. Only the extension check
ignores case. The filename must still match the inventory exactly.

Count the entries in each answer separately from the distinct files in the
index. With `--top-k 6`, five passages and one filename header from the same
file fill all six slots. A seventh entry invalidates the response. The offline
checker uses the expected policy even if a stored request declares a higher
limit and the hashes have been recomputed. The separate `check-restored`
command omits `top_k`, so it accepts at most eight entries.

| Reason | What to check |
| --- | --- |
| `source_count_exceeds_top_k` | One answer contains more source entries than the query allows. Check the retrieval limit and how the provider builds its list. |
| `index_count_exceeds_corpus` | The index reports more files than the complete inventory contains. Check the index and inventory before sending questions. |
| `source_not_in_corpus` | A returned filename is absent from the inventory. Check spelling and case, including any extra documents. |
| `source_locator_mismatch` | A TXT passage has a page or a PDF passage has lines without a page. Check the source metadata in the index. |
| `ambiguous_source_path` | A single inventory entry maps to multiple paths. The current inventory cannot distinguish these files. |
| `source_count_exceeds_index` | The number of distinct documents observed so far exceeds the file count in the initial index snapshot. Check the selected index. |

An oversized index count at preflight stops collection before the first question.
An inconsistent source stops collection with `snapshot_mismatch`. The attempted
row records the reason without the rejected answer or source list. Earlier rows
remain available and subsequent questions stay `not_run`. The offline checker
repeats these checks against the supplied inventory even if every hash matches.

The counts can differ. The index may cover a subset of files, and queries may
retrieve a subset of the index. API v1 supplies no document hash. A single
observed path and a matching filename cannot prove that the file on the server
has the declared bytes. Confirm its identity on the host. Reviewers must check
the actual content supporting each claim.

### Text from an expected document

The collector keeps filename headers and excerpts in the report. The shared
matcher still counts literal filename hits, including headers. During
`check-quality-v2`, at least one matched filename must also identify a source
with `synthetic=false` and a nonblank `excerpt` in that answer.

For example, a header for the expected `report.txt` and text from `notes.txt`
produce `expected_source_without_content`. A later passage from `report.txt`
in the same answer satisfies this check. A missing filename still fails the
shared matcher. Reviewers must determine whether the passage supports the
answer and check every claim against the original documents.

## HTTP response completeness

The Server collector checks the response body before parsing JSON, including
health checks and both index reads. A body shorter than `Content-Length`
fails with `incomplete_response` even if it ends in a complete JSON object.
The collector accepts one decimal length, chunked transfer or a body delimited
by connection close. It rejects repeated lengths, a length combined with
transfer encoding, and unsupported or repeated transfer encodings with
`invalid_http_response`. Without a declared length or chunk boundaries the
client cannot distinguish a normal close from an early close after valid JSON.

The limit for HTTP 200 is 1 MiB. A larger declared or observed size yields
`response_too_large`. For HTTP errors the collector keeps the status and
uses an API error code only from a complete JSON body of at most 4,096 bytes.

On failure, `run-v2` exits 2 and retains earlier rows. A failed question
counts as attempted, its result and answer hashes stay null, and later rows
remain `not_run`. A failed final index read leaves all completed answers in
the report without a final snapshot. Such a report cannot pass the offline
check. The report does not include raw framing headers. Prior reports cannot
establish that their collectors performed these checks.

## Report snapshots and recomputation

A report binds raw seed/manifest/packet identities from the shared contract;
the candidate, model/policy, corpus input and snapshot, model/embedding digests;
canonical pre/post index snapshots and stable revision; all thirty ordered IDs
and selected/omitted/executed IDs. Index metadata includes status, readiness,
file count, revision and `needs_reindex`. Both snapshots must have `ready=true`,
`needs_reindex=false` and a status of `ready_loaded` or `ready_ask`.
The collector rejects `changes_detected` with `index_not_ready` even if the
flags say otherwise. The offline checker reports `index_snapshot_mismatch`
even when both snapshots agree and their hashes match.

The final index GET must echo its own request ID. A replay of the first
response with its original header fails with `request_id_mismatch`. The report
keeps earlier answers but has no final snapshot or digest. A valid response
with a changed snapshot fails with `index_snapshot_changed`, even if the
revision stayed the same. GET IDs are checked during collection only. An
offline report cannot prove which HTTP response was received, and the ID
check cannot detect a cache that rewrites the header to match the new request.

Each selected row binds immutable case hash, canonical request object/hash,
request and response-header IDs, result snapshot/hash, exact answer text hashed
as raw UTF-8 bytes, and canonical documented source objects/hash. Stored source
excerpts/metadata are preserved within API size limits. Unexpected response
metadata is discarded. These are documented JSON snapshots, not raw HTTP wire
bytes, request headers or build attestation. Intended requests for untouched
rows remain `not_run`; attempted calls are not proof of completed inference.
A failed transport call may have no returned request ID; none is fabricated.

Each query needs its own request ID. The HTTP client requires exactly one
`X-Request-ID` response header, even when two values agree. The header and
the JSON body must echo the ID sent with that query. A missing, repeated or
foreign header leaves `header_request_id` null in the v2 report. The collector
keeps the local ID and drops the untrusted response. A mismatch in ID, model,
index revision, role, style or answer language stops collection with
`snapshot_mismatch`. Reusing an ID also stops collection. The offline checker
rejects `duplicate_request_id` across cases even if the report hashes and
review match. Stored IDs alone cannot prove what was sent over HTTP.

The checker revalidates actual rows, response policy/revision/source shapes,
and validates expected model/candidate/policy/corpus/revision types even when
called directly from Python instead of through the CLI. It
recomputes the shared matcher and all stored result/summary fields, and rejects
stale snapshots, identity mismatches, forged summaries, duplicate/drop/reorder,
NaN/Infinity, duplicate JSON keys and invalid types. Full qualification requires
all thirty successful structural and bounded rows (all mandatory fact groups;
strict/loose/hit-ratio thresholds remain 1.0). Unknown 030 is never dropped.
No rounded aggregate or edited `exit_code` substitutes for those checks.

The benchmark matcher remains a bounded word-token/filename predicate checker,
not an entailment verifier. The known wrong mare/wolves claim in RAG-002 can
still accompany the correct Africa fact; whole-answer factual status remains
unknown until a human reviews every added assertion. Tiny fabricated weekdays
and prior negative/historical raw reports remain unresolved evidence.

## Whole-answer manual review

`check-quality-v2` performs no HTTP or key loading. It requires a new Server v2
review bound to the exact raw report, identity, seed, manifest and packet hashes,
all thirty cases in original order, and every case/request/answer/source/result
hash. Do not copy old passing verdicts into a new review.

Top-level review fields:

```json
{
  "schema_version": "localrag.server-eval-review.v2",
  "report_sha256": "<raw-report-SHA256>",
  "identity_sha256": "<report-identity-SHA256>",
  "seed_sha256": "<raw-seed-SHA256>",
  "manifest_sha256": "<raw-manifest-SHA256>",
  "source_packet_sha256": "<bound-packet-index-SHA256>",
  "reviewer": "<actual-named-reviewer>",
  "basis": "operator_attestation_not_automatic_entailment",
  "cases": []
}
```

The empty example fails. Every case record requires `id`, `case_sha256`,
`request_sha256`, `answer_sha256`, `sources_sha256`, `result_sha256`,
`verdict` (pass/fail/unknown), `covers_entire_answer` (boolean), `assessment`
and nonempty `claims`. Each claim has `claim`, `verdict`
(supported/contradicted/unknown), `note` and `evidence`.

Every evidence object names the exact literal source identifier, its actual
manifest-bound SHA256, a typed locator, and a meaningful note:

```json
{
  "file": "<literal-expected-source.pdf>",
  "source_sha256": "<actual-source-SHA256>",
  "locator": {"kind": "pdf", "physical_page": 3, "printed_page": null},
  "note": "<actual-source-content-and-claim-finding>"
}
```

For TXT use `{"kind":"txt","line_range":[37,44]}`. PDF locators require a
positive **physical 1-based page** and optional observed printed label; invented
TXT lines for a PDF do not pass. Physical page existence/content and immutable
source-to-render provenance are not automatically proven by this structure.
The human must inspect the actual source. A filename/hash alone is no fact proof.

Supported/contradicted claims require evidence. An unknown claim may have empty
evidence with a specific missing-source gap note. Passing a case requires an
explicit whole-answer coverage declaration and all its claims supported.
Negative case verdicts need at least one contradicted claim; unknown or incomplete
coverage never passes. The evaluator cannot prove that the reviewer listed every
claim or told the truth. Success is only `passed_with_manual_attestation`, with
`automatically_verified_factual_accuracy=false`, never automatic factual proof.

On success the offline CLI prints `candidate` from the checked commit SHA
and `model_sha256` from the corpus inventory's `model_digest`. The output
`benchmark` contains `seed_sha256`, `manifest_sha256` and `source_packet_sha256`.
Compare these with the approved inputs and the Web result. The inventory
and candidate remain operator declarations. Keep the private report and
review whose exact bytes match `report_sha256` and `review_sha256`. Changing
even a line ending in a review changes its digest. The checker uses the
bytes it validated, without reopening either path.

## Credentials, safe errors and report boundary

Keys come only from the protected plaintext key file/environment as before:
explicit `--key-file`, then LOCALRAG_API_KEY_FILE, then the named `--key-env`.
No raw-token command-line flag exists. POSIX world-readable/group-or-other-
writable key files are rejected; Windows uses operator-controlled ACLs.
Credentials, source/answer/review text and remote exception/error bodies are
never printed. A write error may include a generated recovery filename.
Redirects are refused and URL userinfo/path/query/fragment prefixes rejected.
Known key echoes in responses/settings prevent persistence or requests.

Reports contain sensitive answers and excerpts. The existing fixed repository
ignored `temp/` boundary is retained, with private atomic writes and repeated
symlink/junction/reparse checks before resolution, creation and publication. No new
production override redirects that anchor. This implementation's fixtures,
JUnit and logs use external private test roots; no source cache/venv is created.
Portable pathname checks are not atomic protection against a concurrent
privileged filesystem attacker, bind mounts or all filesystem aliasing.
Existing destinations are preserved on a failed boundary/serialization check.

### Preserving collected reports

Give each `run-v2` or `run --historical` attempt a fresh `--output` under
`temp/`, including diagnostic runs. Omit the option for a name based on the
report ID. An existing report stops collection with `report_output_exists`
before the CLI reads the key or sends requests.

If another writer saves a report at that path during collection, the CLI
leaves it intact and exits 2 with `report_output_conflict`. Look for the
generated `error.recovery_file` in the same private directory. It holds the
new JSON, which may describe an interrupted or incomplete run. Check its
identity, outcome and original bytes before any review. Never use the earlier
file as the result of this attempt.

Publication uses an exclusive rename on Windows and a hard link on POSIX.
If the filesystem refuses publication, check `report_write_failed` for a
recovery filename. Invalid paths and failed serialization may leave no report.

No retries occur after transport/HTTP/snapshot/timeout failures; untouched rows
remain not_run. Default request timeout is 30 seconds, bounded at 3600. A client
timeout does not cancel synchronous server inference. No admin endpoint,
configuration change, model download, index build or server startup occurs.

## Exit codes and remaining work

- 0: qualification-purpose collection completed pending manual review, or the
  offline Server v2 checker accepted full report-bound human attestation.
- 1: bounded/manual/integrity failure, including a diagnostic report submitted
  for qualification. Malformed/incomplete schemas may instead exit 2.
- 2: invalid input/configuration/JSON/schema/source preflight, file/transport/
  readiness/index/snapshot failure. Pre-run failure prints safe error JSON and
  does not fabricate a run report.
- 3: completed diagnostic collection, explicitly nonqualifying even with hits.
- 130: interrupted collection; accumulated attempted and untouched rows retained.

Legacy commands are explicitly historical and nonqualifying even on exit 0.
All ordinary collected reports keep factual_passed=0/factual_unknown=30. Model
evidence kind, candidate and corpus identities are operator-declared, not
cryptographic attestations.

Focused validation: existing historical/safe-output fixtures and new
tests/test_server_eval_v2.py, with stdlib fake clients only for the v2 suite.
No real model/stand/app/container/index/CI run or release was performed.
Benchmark source approval, actual corpus/model/runtime/resource verification,
full authorized default-model execution and whole-answer human review remain
separate open requirements. Web adapters/checker defects belong to the Client
phase; this Server protocol cannot close the Web release gate.
