# Burn-in promotion evidence

Promotion publishes the exact bytes of a signed, certified platform lock. It does not rebuild the
candidate. The governing requirements are [the canonical 2026.1 plan](https://github.com/honua-io/agent-delivery-spec/tree/trunk/.specifica/2026-1-release-plan-ai-cloud-to-maps/),
rulings R18–R21, and [the cut checklist](RELEASE-CUT-CHECKLIST.md). Gates can fail and cannot be overridden.

## Select a lock and start its burn

An all-green nightly strict train resolves component `origin/trunk` heads, produces its own nightly
evidence and mints a signed `2026.1-rc.N` lock. Its journey requirement is the deterministic driver on
the GA cell (`aws-ecs/postgresql`), plus the genuine model on the same cell. A red night mints nothing.

The release captain selects one certified lock as the promotion candidate, deploys its exact artifacts
to the demo and records its byte digest, minting run ID and UTC deployment time (`burnStartedAt`) in
`certification/promotions/<rc-label>.json`. The record follows
[`promotion-evidence.v1.schema.json`](../certification/promotion-evidence.v1.schema.json).
The lock bytes supplied to the checker must be the selected lock's retained artifact, even when the
repository's current `platform-lock.json` names a newer lock.

The burn belongs to that digest. New trunk commits, newer nightly locks and failures of another lock
do not reset it. A failure of the burning lock ends that burn, and the lock can no longer be promoted:
the checker counts every failure of the lock after its minting train completed, so a later
`burnStartedAt` cannot hide one. Fix forward and select a newer certified lock. Never hide a failed
observation by selecting only passing run IDs.

## Required evidence and journey pass rule

The record names exactly one `strictTrains` entry: the successful, non-dry-run minting train, completed
no later than burn start. `rcTrainRunId` names that same run. Its retained `gate-report.json`,
`platform-lock.json` and `run.json` must agree with the record. The report must contain all required
passing gate receipts; its original freshness is checked at minting time.

`evidenceClasses` declares every consumed class as `nightly`. `evidence` contains exactly one run
reference per declared class, with `class`, `runId`, `completedAt`, `status` and `lockDigest`.
The checker requires these thirteen classes and refuses an undeclared, missing, duplicate or
reclassified class:

`build-test`, `contract`, `sbom`, `security`, `upgrade`, `capacity-soak`, `dr`, `ecs-certification`,
`protocol-ledger`, `deterministic-journey`, `nightly-model-journey`, `executable-docs`,
`installed-clients`.

Every class comes from the minting train and appears in its report's `evidenceClasses` array. Every
retained receipt must bind the selected digest; evidence from another lock cannot be carried forward.
An additional consumed class must be declared and retained too, and refuses unless the checker has a
freshness maximum and the fetcher an allowlisted producer for it.

Founder ruling, 20 December 2026: promotion readiness no longer requires the classes
`genuine-model-journey`, `update-rollback` and `cite`. The release promise v2 rows `cite` and
`journey-installed`, which `promote.yml` enforces, cover the certificate and the installed journey.
No class is produced during the burn; the burn is observed by the canaries below.

The required production qualification cell is `aws-ecs/postgresql` on ECS Fargate with RDS
PostGIS. Lambda and EKS observations remain informational.

- `ecs-certification` requires the exact Server OCI digest from the signed lock's retained platform
  manifest and completed PostgreSQL workflow proof. The aggregate `cloud-parity` verdict alone
  does not qualify the candidate.
- `deterministic-journey` and `nightly-model-journey` require the
  completed eight-stage workflow on the PostgreSQL cell. A passing attempt records
  `profile: full-workflow`, `executionOutcome: completed`, `functionalGpExecuted: true`, and
  `jobProof` with `store: postgresql`, a nonempty `jobId`, `terminalState: succeeded`, and
  `outputSha256` for the durable GP output. The ECS certification receipt carries the same
  completion fields. The journey reads `Honua-Job-Store: postgresql` from the successful status
  response for that job ID. The server sets this header when it reads the job row from PostgreSQL.

Each journey cell records `mode`, `attemptCount`, and the complete ordered `attempts` array.
Each attempt records its consecutive number, completion time, status, and lock digest. A
deterministic cell may pass within two attempts if the first failure is attributed to the model
or infrastructure. A genuine-model cell must pass on its first attempt. A separately recorded
infrastructure retry remains diagnostic. Skipped, missing, out-of-period, or wrong-lock attempts
fail qualification.

The live ECS qualification receipt stays blocked while the PostgreSQL producer is pending.
The producer must retain the exact candidate and workflow proof. [ECS PostgreSQL producer (#65)](https://github.com/honua-io/honua-release/issues/65).

The cost reading is cell evidence, not a promotion class (owner decision 9, honua-release#519). Each
cell's gate report carries `cost`, the run carries `finalCost`, and earlier runs appear under
`priorRunCosts`: a live resource-hour estimate from the cell's Terraform state priced by
`e2e/cost-prices.json`, and the Cost Explorer actual for earlier runs grouped by the
`honua-release:run-id` tag once it is settled. A missing, stale, wrong-run or over-ceiling reading
fails the run. The Cost Explorer half reports `tag-not-activated` until the owner activates the
cost-allocation tags; see [Cost evidence](../e2e/README.md#cost-evidence-owner-decision-9-2026-10-10).

Every cell is reached on its own HTTPS name. Certification cells use per-run names under
`*.cert.demo.honua.io`; that is a certification artefact. The product must work on any customer
FQDN, with `Public__BaseUrl` derived from the module's `domain_name` (ruling
`customer-domains-2026-10-11`), so no journey check may assume a honua.io host.

## Canary coverage and promotion time

The burn lasts at least 48 hours. `demoCanaries` names the latest seven consecutive passing scheduled
six-hour canaries for this lock. Each has a distinct run ID and the same lock digest. Intervals must be
5h30m–6h30m, allowing schedule jitter without accepting a missing slot. The latest canary must be no
more than 6h30m old. Continue canaries after hour 48 until promotion.

The fetcher also supplies `canary-sequence.json`, a complete ledger of observed canary runs from the
minting train's completion through evaluation, including failures and lock bindings. Its shape is
`{"lockDigest":"sha256:…","runs":[…]}`; each run carries `runId`, `completedAt`, `status` and
`lockDigest`. Runs are matched to `demoCanaries` on those four fields, so an integer `runId` (as the
GitHub API returns it), fractional seconds and extra fields do not refuse. The selected seven must be
the final seven observations for this lock. Any failed or incomplete observation of this lock since
minting ends the burn, even if seven later canaries pass. A canary that fails before it reads its lock
records a null `lockDigest`; it cannot be attributed to another lock, so it refuses every lock minted
before it ran.

`burnStartedAt` is bounded by observation too. It cannot precede the minting train's completion, and
the lock's first observed canary must complete no more than 6h30m after it. A record cannot claim a
burn that started before the lock was deployed.

Promotion is allowed from hour 48 until any evidence passes its freshness bound. There is no
72-hour deadline and no requirement for later strict trains against newer trunk heads. Every retained
evidence receipt supplies a workflow-produced `freshUntil` UTC timestamp. The checker refuses missing,
expired or invalid bounds and future receipts. It also caps each bound at a policy maximum measured
from the receipt's completion, so no receipt can hold the promotion window open. The maximum is seven
days for every required class.

A producer may set a shorter bound. A declared class with no maximum in the checker refuses. The
evidence completes at minting, so a lock must start its burn within five days of minting to reach hour
48 before its evidence expires. Expired evidence closes the promotion window for that lock; select a
newer certified lock.

## Retained artifact contract and integration

The checker reads these paths under `--evidence-dir`:

| Path | Contents |
| --- | --- |
| `trains/<runId>/` | `gate-report.json`, selected `platform-lock.json`, Actions `run.json` |
| `canaries/<runId>/` | `live-canary-evidence.json` with `candidateLock.digest`, Actions `run.json` |
| `evidence/<class>/<runId>/` | Workflow-produced `receipt.json`, Actions `run.json` |
| `canary-sequence.json` | Complete canary ledger, including failed runs |

A class receipt repeats the record reference fields and adds `kind` and `freshUntil`. Journey receipts
add `cells` with the attempt ledger above. The ECS certification receipt's `candidateImageDigest` is
checked against the image pin resolved from the selected lock and the retained minting train's
`platform-manifest.yaml`; its bytes must match `sourceInputs.platformManifest.sha256` in that lock,
and the pin must equal the lock's sole server image artifact.

Receipt production must fall within the minting run lifetime. These are retained workflow artifacts, never hand-minted summaries. The fetcher must
verify producer workflow identity, successful run metadata, artifact integrity and complete sequence
coverage before invoking the checker. Lock signature verification remains a separate mandatory gate.

`tools/check_promotion_readiness.py` emits `promotion-readiness.json` and refuses before publication
when any condition fails. Its `--lock` is the minting train's retained `platform-lock.json`, never
trunk's current lock. `--lock-history` is retained for caller compatibility and does not affect the
burn: repository lock history describes other candidates too.

`tools/fetch_promotion_evidence.py fetch` builds this layout from Actions. It checks each run against
Actions metadata: the minting train is a successful default-branch run of `release-train.yml` or the
scheduled `nightly-certification.yml`, and each recorded canary is a successful scheduled `demo-canary.yml`
run. It downloads the minting train's `certified-candidate` artifact, which carries the selected lock's
exact bytes, and each class receipt from the artifact `promotion-receipt-<class>` on the run the record
names. That run must be a successful default-branch run of the class's allowlisted producer
(`RECEIPT_PRODUCERS`): every required class comes only from the minting workflows, and a class with no
allowlisted producer refuses. Each
artifact is extracted in isolation and only its expected file is kept (the whole candidate bundle for the
train), so artifact contents never replace the Actions `run.json`. It builds `canary-sequence.json` from every completed canary (scheduled or dispatched) since a day before
minting, reading each run's `candidateLock.digest`. A run that failed before binding a lock is recorded
with a null digest. An earlier failed attempt of a re-run canary is kept as an unattributed failure, so a
successful re-run cannot erase it. A missing receipt is left missing, and the checker refuses it.

The nightly report declares the thirteen class names in `evidenceClasses` and in
`evidenceDeclarations`. Each declaration names its retained receipt and seven-day `freshUntil`. The
report retains the receipt payloads in `evidenceReceipts`. Minting checks every payload against the minted lock's
exact byte digest before signing. Missing, wrong-lock or failed evidence mints nothing; a deterministic
journey cannot stand in for the nightly genuine-model observation.

The train retains its pre-mint inputs as `qualified-candidate`. Only a successful mint uploads the
final `certified-candidate`, combining those exact manifest/matrix bytes with the signed minted lock
and report, and the thirteen `promotion-receipt-<class>` artifacts containing `receipt.json`. Journey
receipts preserve the workflow's recorded attempt timestamps, driver and failure attribution.

The fetcher and checker do not certify a live burn or move a channel.

`request-promotion.yml` runs hourly. `fetch_promotion_evidence.py candidates` lists committed records
at or past hour 48 that have no published release and no promotion request that is pending or was made
in the last 24 hours. For each one, the workflow fetches the evidence and runs the same readiness
check. Only a passing record is dispatched to `promote.yml` as the scoped App identity, where readiness
is checked again behind the protected environment. A record file that is not a readable JSON object is
skipped with a warning rather than stopping the check of every other candidate. `promote.yml` verifies
the lock signature against the validated minting workflow: `gh attestation verify` for a
`release-train.yml` attestation, `cosign verify-blob` bound to `nightly-certification.yml` at the source
commit for a nightly mint.
The independent human approval and signature gates remain mandatory. `promote.yml` signs and pushes
the publication tag, creates the GitHub Release with the minting train's exact signed lock and
artifacts as `honua-2026.1.0` (then `honua-2026.1.Z`), and dispatches `honua-server`'s
`promote-server-tags.yml` on the `ga` channel to move GHCR GA tags (`:<version>`, `:<version>-aot`,
`:<year>.<n>` for patch releases, `:latest`, and `:latest-aot`). `promote.yml` does not move npm
dist-tags, `:stable`, Helm channels, or install-manifest channels; see
[RELEASE-CUT-CHECKLIST.md](RELEASE-CUT-CHECKLIST.md) and
[RELEASE-WITHDRAWAL.md](RELEASE-WITHDRAWAL.md).

Preview qualification is informational; failed or unknown cleanup, leaked run-owned resources and run cost overruns remain fatal. Terraform cloud cells were retired during the 2026.1 cycle (see [RETIRED-CLOUD-CELLS.md](RETIRED-CLOUD-CELLS.md)); 2026.1 has no EKS teardown workflow.

## Owner-approved patch profile (2026-10-17)

First mint stays on trusted trunk. Protect maintenance branches only after an accepted RC and before GA. A patch lock declares `profile: patch`, exact `changedComponents`, and `baselineLockDigest`; its promotion record repeats `profile: patch` and names the authenticated prior certified artifact in `baseline: {runId, lockDigest, releaseTag}`. The baseline must match the exact lock asset of an actual published GA/maintenance release, in the same major/minor series and with a strictly lower patch version (the first patch starts from `honua-2026.1.0`). The checker compares complete component identities, not merely version strings. A successful older nightly is insufficient. Pre-GA patch rehearsals are explicitly non-promotable diagnostics; no short-burn promotion is possible before GA. Require one strict train, at least 12 hours on the actually deployed selected lock and two consecutive scheduled six-hour canaries. GA retains 48 hours and seven canaries. Human approval and App dispatch remain unchanged; promotion publishes the same bytes.

Required evidence classes are unchanged, and every class comes from the patch lock's own minting train. No evidence is reused from the baseline.

The patch mint producer is not implemented by this consumer slice. An end-to-end non-promotable pre-GA patch rehearsal, baseline-certified artifact retention, deployed-lock canary producer binding, and maintenance branch protection remain execution obligations under #380/#386. Code tests do not perform them.

## Selected deployed-lock demo canary (initial ECS adapter)

The existing `demo-canary.yml` remains a daily monitor at 06:23 UTC. Without a selected record its envelope has no `candidateLock` and cannot satisfy a candidate burn. A governed repository variable, `DEMO_CANARY_PROMOTION_RECORD`, selects an already committed `certification/promotions/<label>.json` on protected trunk. While set, scheduled slots at 00:23, 12:23 and 18:23 UTC complete the six-hour cadence. Clearing the selection returns to daily monitoring. Manual runs remain diagnostic: promotion still requires the existing consecutive scheduled observations and failure ledger.

Bound mode obtains the record's exact `certified-candidate` from its successful trusted-trunk mint. It checks retained lock bytes against the record, verifies the minting workflow's signature/attestation and the existing derived-bundle contract, and passes that lock's server revision to the probes. It does not accept a supplied JSON lock or bind the current checkout's lock. The committed expected-GA fixture must still match the selected server revision; fixture drift refuses rather than rewriting expectations.

Activation requires operator-approved variables `DEMO_CANARY_READ_ROLE_ARN`, `DEMO_CANARY_REGION`, `DEMO_CANARY_CLUSTER`, `DEMO_CANARY_SERVICE`, `DEMO_CANARY_CONTAINER` and `DEMO_CANARY_ZONE`. The role must be restricted to read-only observation of the intended ECS service/tasks, ELB routing/target health and Route53 records, with OIDC trust restricted to this repository's protected trunk workflow. This code does not create the role, choose infrastructure identifiers, change variables or claim that this configuration exists.

The initial adapter requires a stable ECS service, one IP target group, direct public Route53 aliases to its active ALB and an HTTPS listener whose forwarding rules all select that group. Live endpoint DNS must match the ALB. Every healthy target must be a running service task; the named server container must report the selected immutable image index or its verified architecture child digest. Bound public and authenticated probes refuse redirects, preventing responses or admin headers from reaching another origin. The workflow repeats observation after the probes and refuses a changed deployment. Missing inputs, unsupported topology, incomplete observations, mismatched images or unavailable AWS reads fail closed. The envelope preserves passing, blocked and failed probe verdicts and records the observed deployment identity with the selected lock. A bound blocked/quarantined or failed observation also fails the workflow after writing that truthful envelope, so the complete burn ledger cannot erase the interruption after later green slots. Unbound daily diagnostics retain their existing behavior.

The ECS demo producer supplies burn observations. Public RC still requires the candidate-bound PostgreSQL ECS workflow receipt and the release promise v2 rows. #475 tracks existing demo failures.
