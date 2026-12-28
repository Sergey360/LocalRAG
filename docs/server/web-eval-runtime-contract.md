# Pure Web evaluation runtime helper

API **1.0.0**, module `localrag.runtime.web_eval_binding`. The separate
[local acceptance process](web-v2-evaluation.md#local-web-acceptance-on-docker-desktop)
calls the helper on a single Web result. Its private envelope and rendered
records stay in memory. Web v2 consumes the ordinary answer, source excerpts
and compact binding. Both datasets still require independent review.

## Trust and public Python API

The helper performs no I/O, network, app/ML imports, model/index measurement or
retrieval. It compares **supplied declarations and supplied observations**. Even
complete matching synthetic inputs can be fabricated; their agreement cannot
establish runtime truth, source reading, model quality or resource permission.
There is no `verified=True`, signature service or protection from a privileged
host operator. The operator must verify the image, model, corpus and candidate independently.
Declaring a candidate and image ID at startup does not establish their origin.

```python
canonical_bytes(value) -> bytes
canonical_sha256(value) -> str
assess_binding(expected, observation=None, retrieval=None, *,
               evidence_budget=262144) -> dict
```

`WebEvalBindingError(ValueError)` exposes stable `code` and `message`: `E_TYPE`
for invalid/coerced/nonfinite/out-of-range values, `E_SCHEMA` for missing/unknown
fields or schema, `E_SOURCE` for unsafe/ambiguous/outside-inventory source records
or invalid locator semantics. Messages contain no supplied private content.
Malformed inputs raise; well-typed missing identities or state mismatches return
unavailable. Explicit null represents a missing identity. Omitted required keys
are malformed and are never default-filled.

Canonical JSON uses UTF-8, sorted keys, compact separators, ensure_ascii=False,
allow_nan=False. Plain null/bool/str/int/float/list/dict only; finite floats,
integers within ±9007199254740991, nesting at most64, UTF-8 strings and string keys.
Object keys must be **exact built-in str**, not string subclasses or other Python
objects; schema validation checks their types before set/hash/equality operations.
Nonplain keys raise E_TYPE without invoking their hash/equality/coercion callbacks
inside the helper. Caller-side dictionary construction is outside this guarantee.
This hardens the plain-Python API boundary, not an arbitrary-Python-object sandbox
or a raw-JSON remote-execution claim. Canonical serialization retains the same
early key-type validation.
Typed policy/budget/locator integers have narrower bounds and reject booleans,
strings, floats and huge integers before conversion. The API receives objects;
it is not a raw JSON decoder. A future boundary reading JSON must separately
reject duplicate keys before producing these objects.

## Exact private inputs

All listed object keys are exact; extras, including caller `verified` flags, fail.

`expected` has `schema_version="localrag.web-eval-expectation.v1"`, `provenance`,
`policy`, `inventory`. `observation` has
`schema_version="localrag.web-eval-observation.v1"`, the same three fields, plus
`index_status`, `needs_reindex`, `index_lineage`.

`provenance` fields are `candidate`, `build_sha256`, `model`, `model_sha256`, `corpus_sha256`,
`index_revision`, `index_artifact_sha256`, `index_build_sha256`. Each may be null
when unavailable. Candidate is lowercase40hex; digests are lowercase64hex; model
and revision are nonempty UTF-8 strings of at most256characters. build_sha256 is
the measured build artifact/image/package identity digest, separately from the
Git source candidate. A bare candidate SHA does not supply the build identity.
Actual candidate/build digest, model/tag digest and revision must equal independently
expected identities. The helper only checks supplied digests, never measures them.

Inventory is null or a nonempty list (max10000) of `{file, sha256}`. File is a
literal relative POSIX identifier (max1024characters), PDF/TXT only in v1. Unsafe
paths, dot segments, control characters, Windows reserved names/characters or
trailing space/dot aliases are rejected without filesystem access. Device checks
apply to **every path component**, case-insensitively: CON/PRN/AUX/NUL,
CONIN$/CONOUT$, COM/LPT followed by1..9 or the literal superscripts¹²³. For this
comparison, use the component stem before its first period and ignore trailing
ASCII spaces in that stem, so NUL .txt and COM1 .pdf are rejected too. This is a
deterministic cross-platform lexical policy, not a host-dependent pathlib test;
accepted identifiers are never renamed or NFKC-normalized by the device check.
Ordinary Unicode, meaningful interior spaces and near-miss names remain literal.
It does not claim universal Win32 namespace validation or filesystem confinement:
the helper never opens source paths or resolves actual devices/symlinks. Duplicate
files or ambiguous basenames (Unicode NFKC/casefold **collision detection only**)
are rejected. Literal identifiers are never normalized/renamed. Canonical corpus
digest is the hash of inventory rows sorted by exact file identifier. Both supplied
inventories must agree and each supplied corpus digest must match that inventory.
This checks declared inventory consistency, not actual file bytes.

`policy` is null or exactly:

| Field | Requirement |
| --- | --- |
| schema_version | `localrag.web-effective-policy.v1` |
| top_k | strict integer1..50 |
| role | `[a-z0-9][a-z0-9_-]{0,63}` |
| role_style | concise, balanced or detailed |
| answer_language | en, ru, nl, zh or he |
| prompt_sha256 | digest of actual resolved prompt/configuration |
| generation_sha256 | digest of actual effective generation identity/settings |
| refinement_sha256 | digest of actual effective refinement identity/settings |
| index_build_sha256 | digest of actual index-build/embedding policy identity |

Hooks must retain the measured canonical policy inputs behind opaque digests;
the helper cannot determine what those hashes describe. Expected, observed and
same-retrieval policies must match in every field. Hashing only role ID misses
prompt/style/language/generation/refinement drift and is insufficient.

`needs_reindex` is an explicit boolean. Availability requires false and
index_status exactly ready_loaded or ready_ask. Other nonempty statuses are
unavailable. `index_lineage` is null or has schema_version
`localrag.web-index-provenance.v1`, index_revision, corpus_sha256,
index_build_sha256, index_artifact_sha256; identity fields may be null if missing.
For availability all must match actual provenance, which in turn matches expected
artifact/build identities. Policy index_build_sha256 must match provenance.
A bare revision UUID or two separately hashed unrelated artifacts are not lineage.
The supplied lineage statement remains an operator/runtime input, not proof that
the index was built from that corpus.

`retrieval` is null or exactly schema_version
`localrag.web-retrieval-observation.v1`, request_id, model, index_revision, policy,
question, answer, records. Request ID is nonempty UTF-8 max200characters; model
max256; question nonempty max8000characters; answer is UTF-8 text (possibly empty).
Index revision/policy may be null when unavailable. Resolved model, revision and
policy must match observation; a fallback model or legacy result cannot qualify.
All records must come from this **one supplied retrieval result**. No callback,
second retrieval, independent later debug snapshot or HTML reparse is accepted.

## Typed source records and rendering

Input record keys: `file`, `source_sha256`, `physical_page`, `line_range`,
`synthetic_filename`, `text`. The parser accepts up to 256 records. For the
result to be available, the count must be between 1 and the retrieval policy's
`top_k`. Each filename header and each chunk from the same file counts separately.
An empty or oversized selection gives `P_RETRIEVAL`. The helper checks the full
list, retains the total count and byte size, and returns no partial payload.
Policy mismatches and byte budget failures are reported independently.
Each literal file and SHA must
match both inventories; an outside-inventory file is malformed, a different
source digest is unavailable. No path/name alias or filename-derived fact is used.

PDF content uses a positive physical1-based page or null, with line_range=null.
TXT content uses physical_page=null and `[start,end]` positive ordered lines or
null. Locator integers are at most2147483647. Unknown stays null. The explicit
`synthetic_filename` boolean distinguishes real content from filename metadata;
true requires both locators null. A real chunk without coordinates remains
**content with unknown locator**, never relabelled filename metadata. The helper
cannot inspect the document to verify that caller's content/synthetic assertion.

Full UTF-8 `text` is retained without a2000-character or first-three-chunks cap.
Normalized output adds `text_sha256`; locator arrays are copied, not aliased.
Source list digest hashes the complete ordered normalized record list, including
file/source identity, honest locator, flag, full text and text hash.

HTML creates exactly **one PRE per typed record**, escaping body markup and
attribute values. It never splits source text on `\n---\n`, scans body-looking
headers or treats escaped `<pre>` text as another record. Attributes identify
source index, literal file, source/text hashes, content vs filename_metadata,
physical_page/line_range/unknown locator kind, and only genuinely known locator
numbers. It does not invent textual canonical headers merely to fit the current
Web-v2 parser. This private representation needs later reviewed renderer/consumer
hooks; it is not presently a source-provenance format the checker accepts.

Evidence size is **canonical normalized source-list UTF-8 bytes plus rendered HTML
UTF-8 bytes**, including escaped expansion/metadata. Budget is a strict integer,
default262144, allowed1..4194304. Overflow returns unavailable with exact count and
byte diagnostics, with no source prefix, binding, envelope or HTML. Caller-owned
inputs are untouched; no silent truncation/drop occurs. The helper operates on
already supplied in-memory text and computes full sizes; callers must separately
bound transport/allocation before building these objects.

## Exact result and envelope

Result fields: schema_version=`localrag.web-eval-availability.v1`, status
available|unavailable, codes, binding, binding_sha256, source_records,
source_records_sha256, rendered_html, envelope, envelope_sha256,
source_record_count, evidence_bytes, trust, quality, resource_approval.

Trust is always `supplied_declarations_and_observations_only`; quality always
unknown; resource_approval always not_granted. When unavailable, binding/records/
HTML/envelope and their hashes are null; diagnostics retain total count and size.
When available, binding has exactly the compatible
`localrag.web-runtime-binding.v1` fields: candidate, model, model_sha256,
corpus_sha256, index_revision, index_policy_sha256 (actual full policy digest),
plus schema_version. Availability is declared-input consistency only.

Stable unavailable codes are returned once, in this order:
P_OBSERVATION, P_BUILD, P_MODEL, P_CORPUS, P_INDEX_PROVENANCE,
P_INDEX_NOT_READY, P_REVISION, P_POLICY, P_RETRIEVAL, P_SOURCE_IDENTITY,
P_EVIDENCE_BUDGET. Multiple failures remain visible; no desired identity fills
an unavailable field. Missing entire observation uses P_OBSERVATION rather than
fabricated individual observations. All provided inputs are still validated.

Private envelope fields: schema_version=`localrag.web-eval-envelope.v1`,
request_id, question_sha256, answer_sha256, policy_sha256, index_revision,
binding_sha256, source_records_sha256, expectation_sha256, observation_sha256,
retrieval_sha256. Text digests hash exact UTF-8, object/list digests use the
canonical JSON above. Envelope digest binds all these fields. It detects changed
input snapshots, not a dishonest observer; a later call revalidates inputs, but
already returned mutable dictionaries are not signed/frozen attestations.

## Integration boundary

[web_acceptance.py](../../scripts/web_acceptance.py) uses a fresh index for a
fixed read-only corpus and the observed Ollama inventory. The
[private producer](../../localrag/runtime/query_evidence.py) checks the selected
count and the effective search limit. The acceptance process compares ordered
excerpts and labels with the same retrieval before confirming completeness.
The ordinary Web application and Server v1 have no control for enabling it.
Independent source review, authorized model runs and whole-answer review remain
separate requirements.
