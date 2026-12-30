# First release cut checklist

The release adopts one candidate, proves its required journeys against frozen inputs,
then publishes only after admission. Retain the exact manifest, compatibility matrix,
platform lock and authenticated producer evidence. A green strict train certifies its
own lock; promotion requires the selected lock's burn, qualification and protected
approval. Publication retains certified bytes and does not rebuild artifacts or move
package, container or Helm channels. Gates can fail and cannot be overridden.

**2026.1 certification scope (release-promise v2, founder rulings 2026-12-08):** the sole
production deployment target is **AWS ECS on Fargate ARM64 (`linux/arm64`)** with RDS PostGIS
and Console hosted in S3/CloudFront, installed via the AWS CloudFormation Launch Stack
candidate package (zero Redis, Hardened default profile). RC and GA admission evaluate the 15
rows of [`certification/release-promise.v2.json`](../certification/release-promise.v2.json)
(see [`certification/RELEASE-PROMISE.md`](../certification/RELEASE-PROMISE.md)) through
`rc-release.yml` / `tools/rc_gate_window.py` using candidate-bound receipts from
`candidate-round.yml`, `exploratory-receipt.yml`, `produce-runs-itself-proof.yml`, the
candidate-image gates, and `security-open-high`.
Lambda and Kubernetes/Helm are **not certified in 2026.1** and their optional evidence
cannot block or replace Launch Stack ECS ARM64 evidence. Docker Compose remains the local
evaluation path, not a certified production target. Embedded Studio is retired per Platform
ADR-0081. This scope supersedes earlier Compose/Lambda/Helm/x86_64 certification notes below.
Read `origin/trunk` or immutable revisions when checking sources. The manifest,
compatibility matrix, and frozen `platform-lock.json` describe each candidate's exact scope.

## Roles and evidence

| Actor | Responsibility |
| --- | --- |
| Release captain | Selects the promotion candidate and requests promotion; records the selected digest and evidence. |
| Release operator | Performs protected-environment approvals and authorized credentialed publication operations; resolves operator rulings and access blockers. |
| Release engineer | Reviews lock, manifest, matrix, immutable workflow receipts and release records. |
| Release CI | Resolves trunk inputs, produces evidence, runs failable gates, signs green locks and executes approved promotion. |
| Component maintainers | Land fixes on trunk and provide immutable public package/image artifacts and evidence producers. |

Attach workflow URLs, immutable digests, source SHAs and retained receipts to the release record.
Missing, blocked, skipped, cancelled, stale or wrong-lock evidence is not a pass. No record or approval
can override a gate.

## 1. Make the nightly strict train self-contained

- [ ] Resolve component `origin/trunk` heads, including the imaged server/Console revisions and published
  client artifact identities. Verify trunk reachability and immutable package/image provenance.
- [ ] Produce the matching manifest and matrix within the train. Establish live contract/schema facts
  from the exact booted server image; verify published client bytes. Do not reuse snapshot-derived facts.
- [ ] Deploy the exact candidate with the `honua-iac` ECS stack: Fargate, RDS PostGIS
  and S3/CloudFront Console. Retain the immutable stack/preset revision and
  live deployment receipt; static stack validation alone is not certification.
- [ ] Produce every nightly evidence class: build/test, contract, SBOM, security, upgrade, capacity soak,
  DR, ECS certification (`ecs-certification`), protocol ledger and journey evidence. Declare consumed classes as
  nightly. No hand-supplied receipt URL or pin is part of the scheduled train.
- [ ] Bind protocol requirements, producer revisions and ledger digest to this train's candidate through
  the producer workflow; do not hand re-pin the ledger after a cut.
- [ ] Run the deterministic journey and the genuine model on ECS. The deterministic cell passes within
  two recorded attempts; a first failure is attributed to model or infrastructure and the last attempt
  passes. The genuine-model cell
  qualifies on its first attempt. `undetermined` counts as a failure. An infrastructure retry is
  recorded separately and does not qualify. Lambda and EKS/Helm observations are optional,
  not certified for rc.2; preserve unknown/failing observations. No Preview success replaces
  an ECS requirement. Enforce the cost ceiling before teardown; overruns fail and tear down.
- [ ] Run all strict automated gates. A green night mints and signs `2026.1-rc.N`; a red night mints
  nothing. Retain the exact lock, manifest, matrix, full gate report and workflow provenance.

Optional Lambda proof (not an rc.2 gate) must include exact-digest deploy/invoke/verify/teardown, true ECR digest,
asserted fixture row count, staging write round-trip, authorization denial and cold-start duration.
Use the isolated staging target. Health-only evidence cannot discharge
[release#282](https://github.com/honua-io/honua-release/issues/282); see the
[Lambda GA bill ledger](https://github.com/honua-io/honua-release/blob/ef69b537be24371b84b8f9a985923bf13d2787f5/docs/2026.1-lambda-ga-bill.md) and
[historical serverless operating limits](https://github.com/honua-io/honua-release/blob/ad4d8b2c1661e0dd06e711b786e00f6037c8c080/docs/2026.1-operating-envelope.md#5-aws-lambda-serverless-supported-target-and-limits).

**Upgrade baseline:** resolve the prior release from current publication history. It is the newest published, non-pre-release `honua-*` GitHub Release carrying the signed
platform lock that promotion publishes (`platform-lock.json` with `platform-lock.sigstore.json`).
`gate-upgrade` and `tools/release_rollback_target.py` resolve it through the same function,
`prior_platform_release` in `tools/check_upgrade.py`. The 2026-08-20 `honua-2026.1` engineering snapshot
is a pre-release without a lock, so it is excluded and remains published unchanged. The upgrade gate
may report the self-limiting first-release basis only when verified publication history has no eligible prior. A failed release lookup is
blocked; it is not evidence that no prior release exists. Same-image lifecycle coverage alone cannot
replace the required two-revision application proof below.

**Compose upgrade/rollback gate (founder decision D9, 2026-10-26, [#950](https://github.com/honua-io/honua-release/issues/950)).**
Historical GA upgrade coverage (not rc.2 production certification) uses the Docker Compose cell `upgrade-compose-normal`
(`gate-upgrade.yml` job `compose-upgrade`; customer steps in
[UPGRADE-RUNBOOK.md](UPGRADE-RUNBOOK.md#6-docker-compose-ga-upgrade-and-roll-back)), plus the scheduled
`upgrade-compose-negative-control`. For a candidate promotable to `2026.1.0` (every `2026.1-rc.N`),
its prior must be the published
`2026.1.0-rc.2` honua-server digest (legacy `2026.1-rc.2` tags are accepted). Missing, ambiguous,
malformed or candidate-identical rc.2 baselines block the cell (strict: fail); GA has no nightly
fallback. GA admission also requires the installed candidate server version and its OCI
`org.opencontainers.image.version` label to match `2026.1.0`; retain the receipt
`versionEvidence` observations and candidate image identity. This does not establish a
platform-wide version audit or installed data-preservation proof.

The legacy GA Compose cell requires `mapEvidence` from the durable map store. It creates a
map draft and immutable version on rc.2, records their identifiers and full saved envelope
snapshots outside uploaded artifacts, then reads the same records after upgrading. The
candidate must preserve map content, seeded layer references, viewport, ownership and version
metadata. The public receipt retains identifiers, snapshot SHA-256 digests and explicit checks;
missing records, unavailable durable storage or changed snapshots fail admission. This proof
covers saved maps, not browser rendering or the remaining client-version acceptance.

The GA Compose cell also requires `credentialEvidence`: the seeded connection metadata and
API key metadata remain unchanged, the saved database credential passes the connection test
without resubmitting its password, and the API key minted on the prior authenticates against
the candidate. Private probe state lives outside uploaded artifacts and is removed on exit;
receipts contain identifiers and check results only. Missing or failed credential evidence
blocks GA admission. This probe does not certify saved maps or other client surfaces.

For GA, `serviceEvidence` also requires the existing published FeatureServer service and
seeded layer to remain available after the candidate starts. The probe compares the
layer schema and both seeded features, including attributes and geometry; a count alone
is insufficient. Missing layers, truncated results, changed content or protocol errors
fail admission even when database checksums match. Public evidence contains only source
identity, checks and snapshot hashes. Full snapshots stay in private temporary state and
are removed on exit. This proves API preservation; browser rendering still needs live proof.


For RC candidates, its prior is the honua-server digest of the newest published
`2026.1-rc.N` release, else the newest signed nightly lock's amd64 image; an rc or lock that ships the
candidate's image is skipped, and with neither the cell is blocked (strict: fail), never the candidate
itself. Every `upgrade-kind-*` fragment is a non-blocking Preview admission receipt. The cells
report `blocked` without provisioning a cluster until a retained managed PostgreSQL restore proof
exists. This is a founder-approved exception to the pre-rc.3 gate freeze.

**Upgrade gate not required for rc.N (founder decision 2026-11-02, ruling
`upgrade-gate-ga-deferred-2026-11-02`).** 2026.1-rc.1 was never announced, so no customer upgrades
from it. `tools/rc_gate_window.py` lists `gate-upgrade.yml` in `GA_DEFERRED`: rc admission reports it
and never requires it. It stays a GA gate; GA admission requires the rc.2 baseline described above.

## 2. Select, burn and qualify a promotion candidate

- [ ] Select a signed certified lock rc.N and verify its signature and minting strict train. Deploy its
  exact artifacts to the demo. Record its digest, deployment/burn-start UTC time and minting run in
  `certification/promotions/<rc-label>.json`; use the retained lock bytes for readiness.
- [ ] Burn that lock for at least 48 hours while trunk continues moving. New commits and newer locks
  never reset it. A failure of this lock at any time after minting ends its burn and it cannot be
  promoted; fix forward and select a newer certified lock.
- [ ] Collect seven consecutive passing six-hour canaries bound to this digest. Retain every observed
  run since minting, including failures, so readiness cannot omit a failure. Continue canaries until
  promotion; the latest seven must meet cadence and freshness bounds.
- [ ] During the burn, observe the seven consecutive passing six-hour canaries bound to this
  digest. No promotion class is produced during the burn ([BURN-IN-PROMOTION.md](BURN-IN-PROMOTION.md)).
  The single GA cell is `aws-ecs/postgresql` (`GA_CELLS` in `tools/check_promotion_readiness.py` and
  `e2e/runner/update_rollback.py`).
- [ ] Optional update/rollback rehearsal (not required for promotion under the 2026-12-20 ruling;
  `aws-update-rollback.yml` currently targets the retired `e2e-cloud-aws.yml` workflow): when
  re-enabled on the Launch Stack path, prove signed rc.3 -> rc.N -> rc.3 application update and
  rollback on the GA cell (`aws-ecs/postgresql`) with an in-flight GP job finishing exactly once.
- For any optional Lambda evidence (not certified for rc.2), attach the exact lock, server SHA, x86_64 source/ECR digests, run URL/times,
  function/alias and before/after/rollback versions, executed serving assertions and teardown inventory
  and outcomes. Re-read contracts from the booted candidate. A source-built substitute or health-only
  receipt cannot discharge the bill's application upgrade/rollback items.
- [ ] The release promise v2 `cite` and `journey-installed` rows pass for this candidate; `promote.yml`
  enforces them directly. Every declared nightly promotion class is bound to this digest; no class
  is carried forward from another lock or hand-minted outside a workflow.
- Preserve Lambda Preview labeling consistency (informational for rc.2). The matrix row is `preview` / `pending`; supported
  status requires the full passed bill and a real HTTPS `qualificationReceipt` bound by
  `qualification_candidate_digest` to the exact manifest. A receipt reference alone is insufficient.

The artifact layout and attempt-ledger contract are in [BURN-IN-PROMOTION.md](BURN-IN-PROMOTION.md).
`tools/fetch_promotion_evidence.py` supplies that layout. The class producers and the lock-bound demo
canary described there are still owed under #386/#381; missing artifacts fail closed. Documentation and checker tests do not substitute for live proof.

## 3. Check readiness and publish

- [ ] Run `tools/check_promotion_readiness.py` against the committed record, selected retained lock and
  verified immutable evidence. Require the minting train, 48-hour burn, seven canaries, nightly journey
  evidence, declarations, bindings and unexpired evidence within the seven-day policy
  maximum. Later strict trains
  certify their own locks and are not prerequisites. Promotion remains open after hour 72 while all
  evidence stays within its freshness bound.
- [ ] Pass the GA documentation gates ([release#379](https://github.com/honua-io/honua-release/issues/379))
  and retain the passing promotion-readiness result with the selected lock and immutable evidence.
  Require the candidate-matched [private security summary](SECURITY-SUMMARY-GATE.md)
  manifest input built on the lane host from the private tracker; retain finding
  dispositions and measured spending ceilings in private operator evidence.
  A historical decision record cannot grant admission or replace a required gate.
- [ ] Rehearse fix-forward patching before GA ([release#380](https://github.com/honua-io/honua-release/issues/380)):
  fix on trunk → next certified lock → 12-hour patch burn and two canaries → `2026.1.1` promotion →
  rollback to the previous promoted lock. Maintenance commits reach `release/2026.1` only as labelled
  cherry-picks ([PATCH-BACKPORT.md](PATCH-BACKPORT.md)). Creating and protecting that branch is a
  founder or release-session step after the accepted RC and before GA. The backport workflow refuses
  to create it. The non-promotable patch rehearsal still needs a published GA baseline.
- [ ] Confirm the hourly `request-promotion.yml` run found the record ready and requested promotion as
  the scoped App identity, then obtain independent protected-environment approval. Verify the lock
  signature and publication tag against the minting train's exact source.
- [ ] Lock the Launch Stack template hosting bucket. This is the last step before publication and is
  done only after the release is fully certified, because S3 Object Lock cannot be turned off once
  it is on (founder ruling, 2026-11-18). Update the hosting stack from honua-marketplace
  `aws/cloudformation/template-hosting.yaml` with `EnableObjectLock=true` (default `false`).
  Review the change set first and go ahead only if `TemplateBucket` shows `Modify` with
  `Replacement: False`: a replaced bucket gets a new name and breaks every published template URL.
  Object Lock does not retain versions stored before it was turned on, so apply retention to the
  published `templates/<version>/` objects (`put-object-retention` or an S3 Batch Operations job).
  Then confirm for `templates/<version>/deploy.yaml`: `get-object-retention` shows GOVERNANCE with
  about ten years left; a write without `If-None-Match` is refused (403) and one with it fails (412);
  a plain delete and a delete of the stored version by `versionId` are both refused (the bucket
  policy denies both outside `templates/qualification*`, and Object Lock refuses the version delete
  without `s3:BypassGovernanceRetention`). Use the identical published
  bytes for the write attempts. If a delete is unexpectedly accepted, stop the cut and restore the
  object at once (removing a delete marker needs a short bucket-policy exception, because the policy
  denies version deletes too). Retain the change set, the retention output and every refusal with the
  release evidence.
- [ ] Promote `honua-2026.1.0` by dispatching `promote.yml` for the selected lock. That workflow
  signs the publication tag with gitsign, pushes `refs/tags/<tag>`, verifies the published tag
  against the certified commit, and runs `gh release create` with the lock assets listed in the
  job. If the tag already exists it verifies instead of re-signing. If the GitHub release already
  exists it exits 1 and does not overwrite it. It dispatches `honua-server`'s
  `promote-server-tags.yml` on the `ga` channel to move GHCR GA tags (`:<version>`,
  `:<version>-aot`, `:<year>.<n>` for patch releases, `:latest`, and `:latest-aot`).
  `promote.yml` does not move an npm dist-tag, a `:stable` tag, a Helm channel, or an
  install-manifest channel. See
  [RELEASE-WITHDRAWAL.md](RELEASE-WITHDRAWAL.md). No rebuild or unsigned update channel ships.
- [ ] Archive the readiness decision, lock, signatures, full receipts, approval and publication URLs.
  Preserve the previous promoted lock as rollback target and the next cut's upgrade baseline.

## Operating safeguards

Identity comes first: verify the running revision before accepting any live observation. Build and full
CI ordering must respect runner capacity; orchestration owns that sequence. Engineers prepare and
verify records; authorized workflows and operators perform credentialed operations. Never place
credentials in this repository. No skipped gate, stale receipt, manual pin cycle or gate override can
turn an incomplete lock into a promotion candidate.
