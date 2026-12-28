# Public archive and snapshot checks

## Desktop publication

The desktop release for Docker Desktop on a PC uses the GitLab merge requests
into `dev` and from `dev` to `main`. The feature MR and the resulting `dev`
revision run the standard tests. The release MR and `main` run
`release_readiness` without publishing. After successful promotion, create
`v0.11.0` on that exact merged commit. Only the push of this tag selects
`github_publish_tag`. It requires the GitLab package, a matching `VERSION`
and a tag that points at the current GitLab `main`. It publishes the filtered
snapshot and tag together, followed by the GitHub release with its files.

For this PC release the independent benchmark review and the 30 Server and
30 Web answers have been deferred. No full qualification result is claimed.
Keep earlier results attached to their own revisions. The manual
`quality_gate_live` job remains available on `dev` for separately authorized
evaluation. Branch protections and project settings are unchanged.

## Public file selection

`scripts/package_release.py --source-ref <commit-or-ref>` resolves a full commit
SHA once. Archive contents, `VERSION` and `.public-mirrorignore` all come from
that commit, including when the working checkout is dirty or a branch moves.
The manifest records the full SHA, archive digest and selected policy digest.
`git_dirty: false` describes committed archive input, not checkout cleanliness.
Both exporters scope `core.autocrlf=false` and `core.eol=lf` to `git archive`.
Caller `core.autocrlf`/`core.eol` settings cannot change payload line endings.
The selected commit's `.gitattributes` still governs text/binary and EOL rules:
`*.bat text eol=crlf` intentionally exports CRLF; `*.sh text eol=lf` exports LF.
Unattributed files and binary/raw CRLF blobs are not manually normalized.
Source blob bytes equal export bytes where committed attributes do not request
conversion; blanket source-blob equality is not the export contract.
The snapshot stages those archive bytes with Git plumbing, bypassing clean
filters and further line-ending conversion, and retains source executable modes.
The ZIP records Unix regular-file modes on every packaging host. Files with
the Git executable bit get `0755`. Other files get `0644`, including entries
with no Unix mode in the input archive. Compare paths, bytes and executable
bits with the selected tree. Whole-ZIP hashes can vary with ZIP metadata.

Inspect the modes with `zipinfo -l`. Extract into a fresh directory and check
the result because the extractor, umask and filesystem can affect access.
The service needs to read the application and list and traverse its directories.
These modes apply only to public files. Keep keys, private configuration and
data volumes outside the extraction directory and retain their private modes.

ZIP packaging and `scripts/publish_github_snapshot.sh` apply the mandatory
`public-v1` safety policy plus the selected commit's exclusions. Runtime data,
recognized credentials, real env/key files and internal coordinator plans or
evidence are omitted. Both exporters reject the basenames `api-key`, `client.json`
and `client-keys.json` at any depth, including ASCII case variants, even with
an empty policy file. Use `config/client.example.json` for the public template.
Keep real keys and profiles outside the checkout. Review the selected contents
for credentials before release. Path filters cannot recognize secrets in
arbitrarily named files.

The default project policy also omits historical planning documents, the
workstation-specific platform baseline and its test, and the original live
probes with fixed Compose settings. Keep these in the full source checkout
for internal checks. If overriding the snapshot policy, retain those exclusions.
The CI publication and release hygiene tests stay in the source checkout alongside
the internal CI configuration and snapshot publisher they exercise.
The portable acceptance tests, product `localrag/runtime` code, public guides
and configuration examples remain eligible for both exports.
Public README links must point to documents retained in the public output.

The root Docker build omits host tests, scripts, documentation, operator
artifacts and platform settings. Both `.gitignore` and `.dockerignore` cover
the default lowercase credential filenames even under custom directories.
Git ignore rules do not remove files already tracked.

The root Docker build, ZIP and snapshot all exclude the legacy
`app/app_new.py` and `app/Dockerfile`. When reusing an image, the candidate
check rejects either file even if it matches the development checkout.
The Linux server build checks mode bits for UID/GID 10001. The isolated
delivery test reads the application under that identity and compares the
files against the candidate on the host.

Ignore rules are case-sensitive root-relative ASCII paths or `*` globs. `*`
also matches slashes; a matched path omits its descendants. Directory trailing
slashes are accepted. Negation, `?`, bracket syntax, absolute/drive paths,
backslashes and parent traversal are unsupported and fail closed. Archive
paths are validated before output. Components ending in a dot/space, reserved
Win32 device basenames and DOS short-name spellings containing `~` followed by
a digit fail closed rather than being normalized. Ordinary UTF-8 filenames and
interior spaces are retained. Symlinks are unsupported. The snapshot
script filters files in its own temporary checkout rather than recursively
deleting paths assembled from wildcard rules. A custom policy path must refer
to a file inside the same selected commit, not an external working file.

Local checks in `tests/test_release_hygiene.py` use two commits with conflicting
working metadata, malformed archives/policies, synthetic secret canaries and
a disposable local bare remote. They compare ZIP and snapshot file sets and
retain examples/code. Paired exports vary caller `core.autocrlf`/`core.eol` and
check an unattributed LF file, native text, binary/raw CRLF, executable modes and
committed BAT/SH EOL rules, with conflicting dirty attributes and clean filters.
These checks do not push to GitHub or GitLab, create a
public release, waive quality gates or certify that every future file is public.
Git and a POSIX shell are required for repository/snapshot cases; an explicit
missing-tool skip is not publication acceptance.

For an approved tagged snapshot the publisher requests a single atomic push of
the public branch and tag without force. An existing tag pointing to a different
commit blocks both updates. Keep the published tag in place and resolve the
version conflict before proceeding.
