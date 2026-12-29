# honua-release

Honua's release contracts, candidate certification, and publication workflows live
here. A release adopts one frozen candidate (`platform-lock.json`), proves its
required rows against authenticated producer receipts, then publishes only after
admission.

## Adopt a candidate

[`platform-manifest.yaml`](platform-manifest.yaml) declares component and client
artifact pins; [`compatibility-matrix.yaml`](compatibility-matrix.yaml) declares
which versions may work together. A candidate is one frozen `platform-lock.json`
whose SHA-256 bytes digest is the **candidate ID**, pinning `serverDigest`,
`installerSha`, `templateSha256`, `consoleBundleSha256`, and `sdkVersions`.

The [release train](.github/workflows/release-train.yml) validates and certifies
candidate inputs. Resolver output and locally generated locks prepare a candidate;
they do not establish installed readiness. The manifest's `clientArtifacts` and
`evidenceSources` pin immutable package bytes and trusted producer revisions for
certification without adding non-shipping tools to the deployable component set.

## Prove the candidate

The [release promise v2 contract](certification/release-promise.v2.json)
([guide](certification/RELEASE-PROMISE.md)) declares the 15 rows required for RC
and GA admission across three groups:

- **Fresh install (6 rows):** [`candidate-round.yml`](.github/workflows/candidate-round.yml)
  exercises `install`, `journey-installed`, `clients-through-waf`,
  `live-regression`, and `runs-itself` (delegating the 10 live fault rows to
  [`produce-runs-itself-proof.yml`](.github/workflows/produce-runs-itself-proof.yml))
  on a Launch Stack installed from the candidate installer package;
  [`exploratory-receipt.yml`](.github/workflows/exploratory-receipt.yml) records
  the 90-minute exploratory session and checks open P0/P1 findings.
- **Candidate image (8 rows):** `full-ci`, `cite`, `aot-regression`, `aot-soak`,
  `security-regression`, `agent-default-deny`, `sdk-contract`, and `supply`.
- **Tracker count (1 row):** `security-open-high`, supplied as a sanitized
  manifest input by a trusted operator.

Each producer runs on `trunk` and uploads row receipts (`honua.release-promise-receipt/v2`)
in its `release-promise-receipts` artifact. Only valid candidate-bound receipts
count; workflow color, merged PRs, local rehearsals, or receipts for another
candidate satisfy nothing. Rows marked `planned` fail closed until their producer
is built and passing on `trunk`.

[`release-gates.yml`](.github/workflows/release-gates.yml) takes one `candidate-lock.json`
through the six gates of the product promise and gives one verdict
([operator page](docs/RELEASE-GATES.md)).

## Publish after admission

The [RC workflow](.github/workflows/rc-release.yml) verifies the candidate lock
and evaluates [`certification/release-promise.v2.json`](certification/release-promise.v2.json)
plus [`certification/rulings.v1.json`](certification/rulings.v1.json) through
`tools/rc_gate_window.py`. It defaults to a dry run and reads receipt history
rather than executing missing gates. Publication requires an admissible result
for the same candidate ID.

[Promotion](.github/workflows/promote.yml) verifies the certified candidate bundle,
readiness evidence, and protected approval environment before publication. Retain
the certified bytes, producer run identities, signatures, and publication
references. AI may propose a release action; the committed gates enforce admission.

## Repository layout

| Path | Purpose |
| --- | --- |
| [`platform-manifest.yaml`](platform-manifest.yaml) | Component, installer, client artifact, and evidence-source pins |
| [`compatibility-matrix.yaml`](compatibility-matrix.yaml) | Declared version compatibility rules |
| [`compatibility-ledger.v1.yaml`](compatibility-ledger.v1.yaml) | Recorded cross-component compatibility ledger |
| [`customer-install-manifest.json`](customer-install-manifest.json) | Published customer install manifest copied to `honua.io` |
| [`certification/`](certification/) | Release-promise v2 contract (`release-promise.v2.json`), rulings, and gate harnesses |
| [`contracts/`](contracts/) | Qualification policy, baselines, exceptions, and security findings records |
| [`docs/`](docs/README.md) | Release runbooks, operating envelope, compatibility, and reference specs ([index](docs/README.md)) |
| [`e2e/`](e2e/) | Cross-component harnesses, canonical scenarios, and upgrade/DR drivers |
| [`tools/`](tools/) | Platform validators, lock generators, receipt evaluators, and self-tests |
| [`schemas/`](schemas/) | JSON Schemas for manifests, locks, ledgers, and receipts |
| [`release/`](release/) | Deployment configurations, evidence producers, and GP process locks |
| [`release-notes/`](release-notes/) | Release notes drafts and published notes |
| [`bom/`](bom/) | Bill of materials documentation |
| [`mcp/`](mcp/) | Release rollback command-line tooling |
| [`.github/workflows/`](.github/workflows/) | Validation, candidate-round, producer, RC admission, and promotion workflows |

See the [release promise v2 guide](certification/RELEASE-PROMISE.md),
[documentation index](docs/README.md),
[release cut checklist](docs/RELEASE-CUT-CHECKLIST.md),
[release requirements](docs/RELEASE-ENGINEERING.md),
[protocol certification contract](docs/PROTOCOL-CERTIFICATION.md), and
[test strategy](docs/TEST-STRATEGY.md).
