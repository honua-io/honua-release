# tools/ — release-repo gate tooling

GitHub Actions supply-chain pins are enforced by `check_action_pins.py`; the review and update
procedure is documented in [`docs/ACTION-PINNING.md`](../docs/ACTION-PINNING.md).

Offline outcome recording and complete-cohort reporting use `outcome_eval.py`
and `outcome_report.py`; see [input pins and denominator rules](../docs/OUTCOME-REPORTING.md).

`ai_journey_eval/` runs agent tasks with and without a skill and decides whether the skill is effective;
see [its README](ai_journey_eval/README.md).

## Launch Stack observations

`launch_stack_observations.observe_stack(aws, stack_name)` collects deployed ECS
identity for the authenticated gate producer. Supply a region-bound JSON client
with the signature `aws(service, operation, *cli_arguments)`. It must complete AWS
CLI pagination; an unconsumed continuation token fails the observation. The module
does not obtain credentials, provision resources or write gate receipts.

Only `honua-gate-*` stacks tagged `HonuaGate=true` with a completed
deployment are accepted. The collector checks stack-owned service/task resources,
a converged Fargate rollout, digest-pinned server configuration, identical running
server digests and ALB `/healthz/ready` targets matching every running task. ECS
container health may be `UNKNOWN` when no container health check is configured;
the independently observed ALB readiness check is required. Incomplete, denied,
unhealthy, rolled-back or changing observations raise an exception.

The returned allowlist contains stack name, observation times, declared image,
CPU architecture, observed platform image digest and healthy task count. It omits
raw stack parameters, task environment, credentials and network addresses. The
producer must bind this observation to the current run and signed candidate.
An OCI index digest can differ from the running platform digest: validate their
relationship using attested image metadata. This collector alone does not prove
AOT, image size, PostGIS-only dependencies, security controls or browser journeys,
and never emits a certification status.

Offline fault tests: `python -m pytest tools/test_launch_stack_observations.py -q`.

## Launch Stack HTTPS observations

`launch_stack_https` checks the effective HTTPS responses and served Console bundle
on one frontend origin:

- `observe_https(request, origin)` checks `/console/` and `/healthz/ready` with
  `request(url, follow_redirects=False)`.
- `observe_hardened_https(request, origin)` sends WAF-allowed browser headers on
  `/console/` via `request(url, follow_redirects=False, headers=...)` and requires
  HTTP 200 plus HSTS, `X-Frame-Options: SAMEORIGIN`,
  `X-Content-Type-Options: nosniff` and `Content-Security-Policy` on `/console/`,
  plus HTTP 200 and HSTS on `/healthz/ready`.
- `observe_console_bundle(request, origin, bundle_bytes)` and
  `verify_console_bundle(request, origin, (bundle_bytes, expected_sha256))` verify
  every Console archive member the CloudFront router serves by name (members whose
  last path segment contains `.`; extensionless SPA routes rewrite to
  `/console/index.html`) using `request(url, follow_redirects=False, headers=...,
  max_bytes=...)`. Subresource assets send `Accept: */*` rather than `text/html`
  so the sweep stays clear of the stack's browser rate-limit rule.

Inject the producer's certificate- and hostname-verifying HTTP transport. It must
preserve repeated header pairs and return `url`, integer `status`, boolean
`redirected`, a `headers` list and raw `body` bytes (bounded by `max_bytes` when
given). Certificate failures and unavailable responses must raise exceptions. Do
not use a transport that disables TLS verification, follows redirects or collapses
headers.

Both readiness responses must be direct HTTP 200 responses with exactly one HSTS
policy. The hardened profile requires `max-age` of at least 31536000 seconds,
`includeSubDomains` and `preload`. The checker deliberately rejects duplicate,
malformed and additional directives rather than interpreting ambiguous policies.
See [RFC 6797](https://www.rfc-editor.org/rfc/rfc6797) and the
[preload header requirements](https://hstspreload.org/#submission-requirements).
These observations check the requested header policy; they do not establish
browser preload-list membership or prove certificate verification independently
of the injected transport. No connection is opened by this module itself.

The header observation output contains observation times, fixed route paths,
status and HSTS lifetime; it omits bodies, URLs, cookies and raw headers. The
authenticated producer must bind the transport and output to the installed
candidate. This is one component of the Hardened profile and never emits a
security certification or gate receipt.

Offline fault tests: `python -m pytest tools/test_launch_stack_https.py -q`.

## `clean_gate_leftovers.py`: what deleted gate stacks kept

A stack made from the customer template keeps its data when it is deleted: a final database snapshot, buckets, log
groups, secrets and keys. The manual workflow `clean-gate-leftovers` lists those leftovers and deletes approved ones.

- `list`, the default, only reads. It writes `candidates.json` (what may go, with type, name, creation date, size,
  owning stack id and reason) and `kept.json` (what stays, and why). Both name resources, so the workflow uploads them
  encrypted and prints only counts and the list's SHA-256.
- `delete` needs the run and the SHA-256 of an approved list, and that SHA-256 must be recorded as the `gate`
  environment variable `HONUA_GATE_LEFTOVER_APPROVED_SHA256`. It takes one resource type and a limit per run, deletes
  only listed items, and checks every rule again just before each one. Encrypted content goes before its key.

An item is listed only when the resource list of a deleted `honua-gate-*` stack proves whose it was, the item carries
`HonuaGate=true`, no live stack has that name or refers to the item, and nothing outside the list uses it. Anything
that cannot be read is kept, and the run is red. An item that changed or grew after the list was made is refused.
Only the gate region is read: a user of a listed resource in another region would not be seen. The rules are in `gate_leftovers/rules.py`.

The `gate` environment provides the secrets `HONUA_GATE_LEFTOVER_PROTECTED` (ids of stacks, and names, that must never
be touched, separated by spaces), `HONUA_GATE_LEFTOVER_PASSPHRASE`, `HONUA_GATE_LEFTOVER_LIST_ROLE_ARN` and `HONUA_GATE_LEFTOVER_DELETE_ROLE_ARN`. To read a downloaded list:
`gpg --decrypt candidates.json.gpg`.

## `validate_platform.py` — Phase 0 source-of-truth gate (issue #1)

Validates `platform-manifest.yaml` + `compatibility-matrix.yaml` and enforces compatibility drift.
The manifest + matrix are only a credible source of truth if something checks them and that check
can **fail** (AGENTS.md: a gate that can't fail is worse than no gate).

Three layers of check:

| Layer | Asserts | Reddens when… |
|---|---|---|
| **structure** | both files parse; required keys present; every range parses; every client/component the matrix names exists in the manifest | a typo'd client, a malformed range, a component with neither a semver `version` nor a `pre-release`+sha pin |
| **coherence** | each pinned semver version **satisfies** every matrix range that names it; the sha couplings (iac/helm → server image, server → db schema) agree between the two files | a pin bumped out of its range, a range tightened past the pin, or a sha/db value that disagrees across files |
| **drift** | vs a git baseline, a matrix range may only **widen** unless the contract's `version` is bumped | a client's support window narrowed (floor raised / ceiling lowered) or a client dropped, with no contract-version bump — the manifest/matrix half of "a breaking change without a MAJOR bump fails CI" |

The proto wire-breaking detector (buf) runs in `gate-contract.yml` against geospatial-grpc's release
tags. The REST/OpenAPI + SDK public-API half runs via `contract_surface.py` (below); this
`validate_platform.py` gate covers the pinned-set + matrix layer.

## `contract_surface.py` — REST/OpenAPI + SDK public-API drift (gate b, `contract-rest-sdk`)

Build-free extraction + diff of the manifest-pinned components' REST/OpenAPI + SDK public-API
surfaces against the committed baseline in `contracts/baselines/<platform>/`. `2026.1-rc.0` is the
baseline-setting release (diff empty ⇒ pass); a later surface change without a baseline refresh
fails. Surfaces are read deterministically from committed source at each pinned sha (no dotnet/npm
toolchain), so re-extraction in CI reproduces the committed baseline.

```bash
python tools/contract_surface.py update      # establish/refresh baseline from current manifest pins
python tools/contract_surface.py check       # gate: pass|fail|blocked (exit 0|1|3)
python -m pytest tools/test_contract_surface.py   # self-test (proves pass/fail/blocked can fire)
```

Repos are expected as siblings of `honua-release` (override with `--repos-root`). The gate workflow
(`gate-contract.yml` → `rest-sdk-api`) clones the pinned components and runs `check`.

### Run

```bash
python tools/validate_platform.py                      # structure + coherence
python tools/validate_platform.py --baseline origin/main   # + drift vs that ref
python tools/validate_platform.py --exact-candidate    # reject release placeholders/fallbacks
python tools/verify_client_artifacts.py                # fetch and hash exact published package bytes
python tools/first_publication_preflight.py --check    # anonymous #57 registry preflight; fails on drift or an invented digest
python tools/verify_evidence_sources.py                # verify producer SHA ancestry + workflow triggers
python -m pytest tools/test_platform.py                # self-test (proves each rule can fail)
```

CI: `.github/workflows/manifest-validate.yml` runs this per-PR (drift vs the PR base) and is
callable by the release train as a reusable gate (`workflow_call`, input `baseline_ref`).

A `bound` protocol ledger requires all three SDK catalog producer commits to equal the
manifest component SHAs and published `clientArtifacts.*.sourceSha` provenance.
`--requirements PATH` selects the catalog for an alternate manifest.
A `pending` ledger permits staging a rebind but fails `--exact-candidate`; FINALIZE restores
`bound` with the verified ledger commit, digest, and requirements revision together.

The validators require `pyyaml`; schema self-tests also require `jsonschema`. `semver.py` is a
minimal stdlib SemVer + range implementation (no third-party semver lib). The two remote pin
verifiers run only for a non-dry-run release cut; they fail closed when published bytes or trusted
producer metadata cannot be fetched.

## Platform lock v1 (issue #231, part 1)

`schemas/platform-lock.v1.schema.json` is the release-candidate identity contract. It carries the
platform identity/status/support tier, immutable source inputs, per-component source revision and
lifecycle, contract/schema versions, exact artifact coordinates and integrity, MCP/catalog/OKF
digests, fixture revisions, SBOM/provenance references, and release notes.

Generate an honest partial lock and its release worklist:

```bash
python3 tools/generate_platform_lock.py --output /tmp/platform-lock.v1.draft.yaml
```

The generator writes the partial draft but exits 1 while any value cannot be resolved from
`platform-manifest.yaml` and `compatibility-matrix.yaml`. Missing values are omitted—not replaced
with placeholders—so a non-zero result is expected until release manufacture/signing (part 2)
supplies registry and evidence identities.

Declare component `contractVersions` and `schemaVersions` as non-empty mappings of
names to exact strings in the manifest, including under `experimental`. For example,
`schemaVersions: {metadata: "2.0.0-alpha.1"}` retains the metadata schema version in
the lock and its customer records. Numeric YAML values, placeholders, floating names
and ranges are refused. The existing `dbSchema` field supplies
`schemaVersions.database`; if both are declared they must agree. Missing declarations
still block signing. Candidate binding requires both maps to equal the frozen input,
so a completed lock cannot silently add versions absent from the reviewed manifest.
These checks bind declarations; the candidate owner must obtain their values from
the exact published artifact or running candidate and retain that verification evidence.

Every fact the lock carries outside `components` — the MCP/catalog/OKF content digests, fixture
revisions, SBOM/provenance references and the release notes — is declared by `platformLockEvidence`
in `platform-manifest.yaml`, at immutable coordinates. `tools/release_facts.py` holds those rules
once, so the generator, the semantic validator and candidate binding cannot drift: a content
digest is the byte SHA-256 of one file at a 40-character revision; evidence URIs must be
content-addressed and may not float in any path segment (`latest`, an unpinned `oci://` reference,
a `/blob/<branch>/` source, `https://host/releases/latest/download/sbom.json`); SBOM and provenance
must name components of this candidate and cover every component whose artifacts it publishes; a
content digest may not contradict a component's `spec:` artifact for the same repository; one
fixture repository path carries one revision; and release notes enter the lock as
`repository@revision:path#sha256:<digest>`. Candidate binding compares all five fields for equality
with those declarations and refuses to bind while any `$.sbom`/`$.provenance` fact is unresolved,
so a manufactured lock can neither introduce a release-level fact, drop one, nor be signed with
evidence that is not bound to it. Every release-level revision is also a `trunk_reachability` pin.

Re-read every declared content digest at its pinned source revision (`manifest-validate` runs
this on each pull request; `--source-root` reads local git objects instead of the GitHub API):

```bash
python3 tools/verify_content_digests.py platform-manifest.yaml
```

Validate a manufactured lock:

```bash
python3 tools/validate_platform_lock.py platform-lock.v1.yaml
python3 -m pytest tools/test_platform_lock.py tools/test_verify_content_digests.py
```

Validation refuses placeholders, floating tags, carried-forward/source-built identities, missing
type-specific integrity, and any mismatch between a component source revision and the revision
attested by its released artifact.

## `validate_customer_install_manifest.py` — customer install profile publication gate (release#314)

`customer-install-manifest.json` is copied byte-for-byte to the public site
(`https://honua.io/data/customer-install-manifest.json`) for the customer install guides. The
required `validate` check (`manifest-validate.yml`) runs this validator on it and on a drifted
negative fixture that must fail.

| Layer | Reddens when… |
|---|---|
| **structure** | duplicate JSON keys, or any violation of `schemas/customer-install-manifest.v1.schema.json` (schema version, status, qualification flags, server identity, client and supporting-image pins) |
| **qualification** | a `pre-cut-rehearsal` claims exact-candidate or clean-Windows qualification, clean-Windows is claimed without exact-candidate, or a `release-candidate` is not the certified candidate |
| **server** | the image repository or registry manifest URL disagrees with the pinned digest; the digest and source commit half-match `components.honua-server`; a compatibility-ledger platform lock names the digest with another commit; a release candidate is absent from the ledger |
| **clients** | a Honua client is not pinned in `clientArtifacts`, omits its source identity, or any copied version, digest/integrity, filename, repository, source commit, publication state, registry or targets differs from its pin; a PyPI URL names another file or version |

```bash
python3 tools/validate_customer_install_manifest.py
python3 -m pytest tools/test_validate_customer_install_manifest.py
```

## Compatibility ledger and release inspection (issue #233, part 1)

`verify_sdk_baseline_sources.py LOCK` verifies consumed manifest contents and SDK
declaration byte hashes against their immutable GitHub sources. It runs in the
live train before artifact certification and in the compatibility table's strict
`--check`. Offline usage: `--source-root ROOT`, with Git repositories at
`ROOT/OWNER/REPO`; pinned commit objects are read instead of working files.
Missing introduction metadata still fails qualification. Source byte verification
does not replace each SDK's runtime declaration generation/drift checks.

`server_publication_history.py collect|verify` enumerates the server publisher's
`tags`, `releases` and `git/refs/tags` namespaces and writes
`certification/sources/server-publication-history.v1.json`. `verify` accepts the
receipt only when each source is the exact `api.github.com` collection, each count
is a genuine nonnegative integer, and all three are completely enumerated and empty. One ref
of any shape withdraws the first-release introduction model, and every capability
then needs its own introduction evidence again. The lock pins the receipt at
`components.honua-server.publicationHistory`, and `verify_sdk_baseline_sources.py`
binds that pin to the committed bytes. The receipt records a past observation and does
not expire. The gate proves current emptiness by re-enumerating live (`confirm_current`, or
`verify --confirm-current`) and qualifies on that reading; `--source-root` is a
byte check only and refuses a first-release lock offline.

SDK minimum-server derivation, the first-release model, and unresolved publisher
requirements are documented
in [SDK-SERVER-BASELINE-RULE.md](../docs/SDK-SERVER-BASELINE-RULE.md). Generate the
[customer table](../docs/SDK-SERVER-COMPATIBILITY.md) from a release lock with
`python tools/generate_compatibility_table.py <lock>`. `--check` fails on absent
capability introduction evidence or declaration/lock drift. `--check-output` only
checks documentation freshness and does not qualify a release. The complete lock
validator also requires the derived baseline for each official SDK/protocol entry.

`schemas/compatibility-ledger.v1.schema.json` defines digest-keyed release/artifact,
component/release, server/client receipt, upgrade/rollback, and experimental-exclusion edges. It
references packet 66's `platform-lock.v1` schema rather than redefining the lock contract. Lock keys
are SHA-256 digests of UTF-8 canonical JSON (`sort_keys=True`, compact separators, no NaN).

Inspect a local lock or a server (servers expose the lock at
`/.well-known/honua/platform-lock`):

```bash
./honua release inspect path/to/platform-lock.v1.yaml --ledger compatibility-ledger.v1.yaml
./honua release inspect https://server.example --ledger compatibility-ledger.v1.yaml
python3 tools/validate_compatibility_ledger.py compatibility-ledger.v1.yaml
```

Run from this checkout with Python 3, PyYAML, jsonschema, and referencing installed;
adding the checkout directory to PATH also enables `honua release inspect` and
`honua compat check`. The direct Python tool invocations remain supported.

Only an immutable receipt attached to the exact lock digest is reported as certification. Matching
versions, a known release, or an absent receipt never imply compatibility or certification.
Inspection includes each exact component record's certified releases and incoming/outgoing
upgrade edges with their recorded rollback result. A generic rollback result does not establish
that the previous application can read the migrated schema or that database rollback is safe.

Check an exact server digest (or endpoint exposing a platform lock) against a client coordinate or
local `.nupkg`, `.whl`, or npm tarball:

```bash
./honua compat check sha256:<server-digest> '@honua/sdk-js@0.0.12-alpha.0'
./honua compat check https://server.example path/to/Geospatial.Grpc.1.0.0.nupkg
```

The result is `CERTIFIED`, `INCOMPATIBLE`, or `NOT-CERTIFIED`. Only an exact pair receipt can yield
the first two states. Artifact publication receipts and version matches are deliberately ignored
when deciding server/client compatibility. Exit status is 0 only for `CERTIFIED`, 1 for either
non-certified result, and 2 when an input or ledger cannot be resolved safely.

A local archive is hashed and inspected from the same bytes. Its name, version, and SHA-256
must all match `clientServerCertifications[].client`, including the optional `sha256` field.
Historical receipts without a package digest remain usable for coordinate lookup; they cannot
certify local bytes. A coordinate lookup answers the ledger's declaration for that exact spelling
and version; use the package path to verify downloaded bytes. Rebuilt packages with unchanged
versions return `NOT-CERTIFIED`. Multiple matching receipts or ambiguous archive identities
are refused. npm identity comes only from `package/package.json`, not bundled dependencies.

## `tag_signing.py` — signed publication tags (issue #236)

Produces and verifies annotated **signed tag objects** against
`certification/release-controls/tag-signing-policy.json`. GitHub's
`required_signatures` rule verifies commits, a ruleset `update`/`deletion` rule
gives immutability, and `gh release create` writes a lightweight tag with no tag
object; none of the three is a signed tag, and all three are refused.

```bash
python3 tools/tag_signing.py check-policy
python3 tools/tag_signing.py publication-tag honua-release 2026.1-rc.1
python3 tools/tag_signing.py verify honua-release <tag> --git-dir . \
  --allowed-signers /path/to/allowed_signers
python3 tools/release_controls.py operator-actions
```

The trust policy carries **fingerprints only**. Public keys live in an
operator-supplied allowed-signers file that is never committed, and any principal
in it whose fingerprint the policy does not name is rejected.
`release_controls.py audit --signing-receipts --release-identity` drops the
signed-tag failure only when the receipt is bound to the committed policy's exact
bytes, matches the audited release tag and candidate revision, and re-verifies
cryptographically against the tag object in a real repository. The audit also
checks namespace parity itself, and `check-policy` runs in the branch-protected
`validate` job so drift cannot land. The policy nominates keyless `gitsign` signers
for `honua-release` and `honua-mobile`; the other four repositories still nominate
none and fail closed. See
[release-controls/README.md](../certification/release-controls/README.md).

## `candidate_binding.py` — certified-candidate integrity boundary

Packages the frozen `platform-manifest.yaml` and `compatibility-matrix.yaml` with the platform gate
report. The report binds both files by SHA-256 and size and records the certifying source repository,
source SHA and branch, workflow path, run id and attempt, and explicit `live`/`dry-run` certification
mode. `promote.yml` fetches the selected run, repository, and branch from the GitHub API. It requires
the run to be successful, from the protected current default branch, and bound to `live` mode. It
then requires all identity fields and both artifact digests to match before it parses the manifest,
generates a BOM, signs anything, or creates a release. Missing protection and legacy reports without
an explicit boolean `dry_run` field fail closed.

Promotion also preflights the `release-promotion` environment. It requires a protected-branch deployment
policy and the configured human reviewer before doing release work. This is deliberately stricter
than merely naming an environment in workflow YAML, because GitHub can otherwise create an
unprotected environment implicitly.

The release train publishes the three files together as the immutable `certified-candidate` artifact.
Promotion checks out release tooling at the certified source SHA and passes the bundled files by
explicit path; files from the branch that happens to be current at promotion time are never inputs.

```bash
python -m pytest tools/test_candidate_binding.py tools/test_finalize_release.py tools/test_workflow_contracts.py
```

## `check_capabilities.py` — docs gate (h): advertised-vs-actual + `capability-key` evidence (honua-release#59)

Every `shipped` claim in `docs/capabilities.yaml` needs `evidence` that resolves to something real:
`canonical-check`/`gate`/`test` (unchanged), plus a new `capability-key` kind that resolves against
honua-evidence's `capability-matrix.v1.json`. A claim passes only if the matrix key has an implemented
(non-experimental) surface, `provingTestCount` at or above `docs/capabilities.yaml`'s
`defaults.minProvingTests` floor, and 100% CITE pass rate on every joined suite. The matrix is fetched
by the calling workflow (`gate-docs.yml`, raw.githubusercontent pinned to `HONUA_EVIDENCE_REF`) and
handed in via `--capability-matrix`/`HONUA_CAPABILITY_MATRIX` — a missing/unfetchable/malformed matrix
resolves every `capability-key` claim to `blocked`, never a fake pass.

```bash
python tools/check_capabilities.py --capability-matrix path/to/capability-matrix.v1.json
python -m pytest tools/test_check_capabilities.py -q
```

## `check_evidence_map.py` — evidence representation validation

Parses an explicitly supplied audit Markdown table into per-packet instances and
validates row families, priorities, dispositions, six nonempty cells, unique IDs,
and proof links pinned to one revision against the retained
`schemas/2026.1-evidence-map.schema.json` contract.

```bash
python tools/check_evidence_map.py --map path/to/audit.md
python tools/check_evidence_map.py --map path/to/audit.md --emit out/evidence-map.instance.json
python tools/check_evidence_map.py --map tools/fixtures/evidence-map.synthetic.md --self-test
python -m pytest tools/test_evidence_map_schema.py -q
```

The docs workflow tests the representation with synthetic examples. Those examples
and a successful schema check are not product proof or a candidate-bound receipt.
Actual release evidence must still satisfy the certification and promotion gates.

## `check_ga_surface.py` — docs gate (h): advertised-GA ⊆ evidenced-GA (honua-release#59)

Sibling of the above: applies the SAME GA criteria (`check_capabilities.resolve_capability_key`) to
EVERY matrix key the server implicitly advertises as GA — `noSurface` falsy, no non-GA `status`
(per `certification/ga-capabilities.v1.json` `nonGaStatuses`), and `maturity.implemented > 0` — not
just the hand-picked `docs/capabilities.yaml` claims. Reports
per-key verdicts so a red is diagnosable. Wired into `gate-docs.yml`'s `ga-surface` job; in bootstrap
(PR / dry-run train cut) a real fail is reported (`blocked`, not reddening the train) since it will
legitimately surface pre-existing honua-server gaps ahead of a companion re-grade fix; `strict` (a
real cut) enforces it fully.

```bash
python tools/check_ga_surface.py --matrix path/to/capability-matrix.v1.json
python -m pytest tools/test_check_ga_surface.py -q
```

## `check_evidence_freshness.py` — freeze-phase gate: evidence lineage + freshness (honua-release#60, #84)

Proves the honua-evidence capability matrix backing the claims above is actually ABOUT the release
candidate's pinned honua-server SHA (`platform-manifest.yaml`) and isn't stale, before a candidate is
certified. `lineage` needs the sha ancestor/descendant relationship (computed by the workflow shim,
`gate-evidence.yml`, via the GitHub compare API — never inside this module); `freshness` reads each
configured producer's age from the matrix's own `freshness` block against thresholds in
`certification/evidence-freshness.yaml`. A missing matrix, undecidable lineage, or a producer absent
from the freshness contract (honua-io/honua-evidence#8 pending) reports `blocked`; a genuinely
diverged sha or stale producer is `fail` in both dry-run and real cuts.

Two more checks landed with honua-release#84:

- **`ledger`** — the matrix's own `generatedAt` against `ledger.maxAgeHours`. Every per-producer
  verdict is computed from timestamps honua-evidence's aggregator stamps, so a *stalled* aggregator
  freezes them all at whatever they last said. On 2026-08-16 exactly that happened for 42h
  (honua-io/honua-evidence#17) and this gate stayed green the whole time, because the frozen
  `server-matrix` `fetchedAt` was still inside its 48h window. Checking `generatedAt` directly names
  the real failure instead of misattributing it to whichever producer ages out first.
- **`producer:<name>`** — every producer the ledger carries, not just the two with thresholds. One
  the ledger self-reports as `stale`/`missing` must be named in the config's `acknowledged:` block
  with an owning issue and an unexpired `reviewBy`, or the gate goes red. Same contract, and the same
  reason, as the demo canary's `e2e/canary-quarantine.yaml`: a known gap must be owned, never silent,
  never deleted. An acknowledgement never overrides a real threshold, expires hard at `reviewBy`, and
  is annotated as rot once its producer recovers.

```bash
python tools/check_evidence_freshness.py --manifest platform-manifest.yaml \
    --matrix path/to/capability-matrix.v1.json --lineage-status ancestor
python -m pytest tools/test_check_evidence_freshness.py -q
```
