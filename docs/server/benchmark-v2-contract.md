# Benchmark v2 foundation contract

The version of a question set is independent of the Server and Web report
formats. Both collectors take an explicit seed, matching manifest and private
source directory. They default to dataset 2.0.0. Both datasets are provisional
and require independent review of all 30 cases.

## Edition question in dataset 3.0.0

Dataset [3.0.0](../../eval/benchmarks/rag_eval_extended.v3.json) and its
[manifest](../../eval/benchmarks/rag_eval_extended.v3.manifest.json) use contract
`1.1.0`. The parent is the exact LF seed 2.0.0 in `330bdca`. All 30 IDs, their
order, source names and thresholds are preserved. RAG-030 asks which edition of
the 1987 primer is shown. S05, physical page 5, reads «Издание седьмое».
The original question about grade stays unresolved in dataset 2.0.0.
RAG-003 asks who delivered the telegram. “Шакал” is enough, with
`Айболит.txt` as the source (lines 37–40). A sender alone does not answer
the question. RAG-012 asks who the drawing textbook is for. S15, pages 5–6,
identifies architecture students. “Для вузов” alone is too broad.

Matcher `localrag.facts.v2` adds an optional `whole_answer` list for one fact
group. Each such alternative must match the complete normalized token sequence.
For example, «7» alone can match, while «7 класс» cannot. The original `any_of`
list still matches bounded consecutive tokens. A hit does not verify other
statements. Dataset 2.0.0 rejects the extension and retains its original matcher.

The separate private directory contains the four original files as historical
references plus `source-amendments-v3.json` and `S05-p005.png`. The amendment
records the parent identities, reasons for each change, exact sources,
locators and the page image for RAG-030. The earlier review artifacts describe the parent only.
Keep both private directories outside the checkout. To inspect the draft
without loading an application, a model or a key, run

```sh
python scripts/benchmark_contract.py   --seed eval/benchmarks/rag_eval_extended.v3.json   --manifest eval/benchmarks/rag_eval_extended.v3.manifest.json   --source-packet-dir "$BENCHMARK_V3_PACKET" --preflight
```

An intact draft exits 1 with `P_PROVISIONAL` and `P_REVIEW_PENDING`.
For either v2 collector or checker, choose that same pair with `--seed-file`
and `--benchmark-manifest`, plus its own `--source-packet-dir`. Qualification
still requires independent source approval, all 30 answers, and review of
each answer in full. Earlier results stay attached to their own input hashes.

## Stable API checkpoint

Import `scripts.benchmark_contract`, or `benchmark_contract` from an existing
directly executed script in `scripts/`. Imports perform no I/O or app/ML imports.

```python
load_benchmark(seed_path: str | Path, manifest_path: str | Path | None = None, *,
               historical: bool = False, parent_seed_path: str | Path | None = None,
               source_packet_dir: str | Path | None = None) -> BenchmarkBundle
match_case(case: dict, answer: str, source_files: list[str]) -> dict
release_preflight(bundle: BenchmarkBundle) -> dict
```

`BenchmarkContractError(ValueError)` exposes `code` and `message`. Invalid input
raises one of `E_IO`, `E_JSON`, `E_SCHEMA`, `E_TYPE`, `E_HASH`, `E_LINEAGE`,
`E_COVERAGE`, `E_LEGACY`, `E_PACKET`. Unknown fields, duplicate JSON keys,
non-finite numbers and invalid types fail closed.

`BenchmarkBundle` is a frozen dataclass with `seed`, `manifest`, `seed_sha256`,
`manifest_sha256`, `source_packet_sha256`, `case_ids` (tuple), `historical` and
`source_packet_verified`. Frozen fields do not make the nested dictionaries
immutable; callers must not mutate a loaded bundle. Preflight revalidates it.
Private canonical fingerprints detect accidental nested mutation without adding
public constructor fields. These in-memory checks are not a signed attestation.
The loader also privately retains the resolved parent seed path used for
validation. Preflight re-reads that same path and verifies the immutable legacy
byte identities again, including when an explicit relative path was supplied
and the caller later changes working directory. Keep that parent file readable.
This does not add a public bundle field or weaken lineage/mutation checks.

The optional stdlib CLI supports `--seed`, `--manifest`, `--historical`,
`--source-packet-dir` and `--preflight`. Exit 0 means inspection completed,
not approval; `--preflight` exits 1 for source-approval blockers. Exit 2 returns
`{"error":{"code":...,"message":...}}` for invalid input. Other output is the
preflight result as JSON. Importing the module does not run the CLI.

`match_case` returns `status` (`passed|failed|unknown`), `fact_count`,
`matched_count`, `hit_ratio` (`float|None`), `facts` (objects with `id`, `matched`,
`matched_variant`), `source_matches`, `source_ok`, `passed` and
`whole_answer_factual_accuracy="unknown"`. It accepts a validated case, an answer
string, and literal source filenames (not paths; repeated chunk filenames are
allowed and yield one source match). A bounded pass proves only
declared fact-token and source-filename matches, including in a contradictory
or otherwise false whole answer. No fact/answer-derived aliases or case-ID
special cases exist in the matcher.

`release_preflight` returns `approved`, `errors` (`code`, `message`),
`unknown_case_ids`, `pending_review_case_ids`, `case_count`, the three identity
hashes, `whole_answer_factual_accuracy="unknown"`, and
`resource_approval="not_granted"`. Approval blockers are `P_LEGACY`,
`P_PROVISIONAL`, `P_PACKET`, `P_SOURCE_UNKNOWN`, `P_REVIEW_PENDING`.
Approval is an operator source-review declaration, not cryptographic source
truth, runtime/model/corpus attestation, a whole-answer review or run permission.

## Files, identities and lineage

Dataset 2.0.0 uses `localrag.benchmark.v2`, benchmark `rag_eval_extended`,
version `2.0.0`, matcher `localrag.facts.v1`. The separate manifest schema is
`localrag.benchmark-manifest.v1`. Exactly the same thirty IDs, order, source
lookup identifiers and topics descend from the immutable parent. Manifest case
hashes bind old/new case objects, questions and predicates using sorted compact
UTF-8 JSON (`ensure_ascii=False`, `allow_nan=False`); question hashes use raw
UTF-8 text. Source locators are relative identifiers plus SHA256 and physical
PDF page or TXT lines. No private local paths, images, books or model answers
belong in either tracked JSON.

Parent Git LF bytes have SHA256
`4a7e8ac7eae49d559fe55f9e8360ea09373c5d5d1d35cda7b22911510e67b98c`.
Historical Windows CRLF bytes have SHA256
`f9ea4aad326c285b3f6951e506e4eb59f4ae57ad878e734cb376e4ab9f35a1ed`.
Only CRLF-to-LF normalization relates these two known identities; the loader
does not rewrite historical files/reports. `.gitattributes` scopes LF to the
seed and manifest pairs for both datasets. New raw seed bytes are bound by the manifest. Its own
raw hash is computed by the loader, never embedded self-referentially.

Actual initial v2 raw identities (LF):

- Seed: `ea9884322cb5c4d96ebb4127f463b64fe62ac2a87bb3b463a0a1602418555513`.
- Manifest: `ad614c1387e7bcd2854672355e9a59b61b7b3a1490720f023345ec905c695eea`.
- Source packet index: `e440beeb54a94fefac60b7b0eed136b6b358be14bb5ce1d7ff94f90a010eafd2`.

Four actual private packet files are bound by relative names and raw hashes:
`cases.json`, `reviewed-sources.json`, `source-grounding-prep-20261015.md`,
`verification.json`. The packet digest is SHA256 of their canonical JSON
`files` mapping. `source_packet_dir` optionally verifies their actual bytes;
without it, preflight cannot approve. Hashes prove byte identity, not reading,
factual correctness or immutable source-to-render provenance. Parent source
path may be explicitly supplied for historical checkout compatibility.

Legacy v1 loading requires `historical=True`, array input, no manifest, and
the known full original seed identity. It is inspection only; a v1 list never
becomes a v2 bundle or v2-qualified report. Supplying historical mode for a v2
envelope also fails.

## Facts, equivalences and pending approval

Each supported case has nonempty `facts.all_of`. Every group is mandatory;
`any_of` contains only reviewed equivalent spellings/forms of that single fact.
Token matching uses Unicode NFKC, casefold and Unicode word tokens. Punctuation
and spacing between initials are normalized; words/numbers are never repaired
by edit distance, fuzzy/OCR rescue, stemming or model-derived aliases. Whole
tokens preserve distinct `V` and `XV`. Literal filenames match exactly.

Grade forms in 006/013/014 explicitly express the same source-supported first
grade; they are not a general conversion of old AND lists into OR. Other
mandatory facts remain separate, including both range endpoints and all list
members. Equivalence rationales and exact source references are authored before
any model run. These are operator source-preparation claims pending independent
release review; an approved fixture does not approve this real dataset.

Changes preserve topics: 019 asks for both compilers of the actual chrestomathy;
020 corrects that genre but keeps V-XV; 022 corrects Pankratova's factual spelling
while preserving the misspelled literal filename; 025 asks for all five authors,
with Markushevich optionally correctly identified as editor. Kolmogorov in 005
remains a supported coauthor and editor. Coauthor notes guard against sole-author
claims but do not implement a whole-answer verifier.

In dataset 2.0.0, RAG-030 retains the original question and unresolved predicate `1`, with
`facts=null` and `grounding_status="unknown"`. Nothing infers grade from its
filename or first-schoolbook wording. Matching returns unknown/false with
`hit_ratio=None`; it is never removed from the thirty-case denominator.

The actual manifest is **PROVISIONAL / NOT RELEASE APPROVED**. Approval needs an
approved manifest declaration, verified private packet bytes, supported source
grounding and a named approved review for every case. Review evidence remains
operator attestation. Independent review is pending for both datasets.
The unresolved grade question additionally blocks dataset 2.0.0.
Thresholds remain strict=1.0, loose=1.0, hit_ratio=1.0; the loader rejects other
values/types, including NaN. No run has occurred and no 9B window is authorized.

## Collector and checker inputs

[Server](server-v1-evaluation.md) and [Web](web-v2-evaluation.md) load the same
source contract and keep separate report and review protocols. Qualification
requires preflight and the exact seed, manifest and private packet identities.
Each checker recomputes results from the 30 rows. Historical results and
known RAG-002/tiny negative evidence stay intact.

An authorized future exact-candidate run still requires independently measured
resources/model/corpus/index identities and whole-answer manual review. Source
references and unit fixtures cannot provide that evidence in advance.
