# Release gates: write a lock, run the driver, read the verdict

`candidate-lock.json` says exactly what a release candidate is. `release-gates.yml` takes that lock through six
gates, one per sentence of the product promise, and gives one verdict. It runs beside the release train and does not
publish anything.

## Write a lock

```bash
git fetch origin --tags
python3 -m pip install -r tools/requirements-validation.txt
python3 tools/candidate_lock_file.py write --out candidate-lock.json
```

The command reads the pins of current trunk (`--commit` picks another trunk commit), prints the lock's digest and
builds nothing. It refuses a manifest with anything unpinned, including an unpublished installer package. The lock is
a working file: do not commit it.

It holds the server images, both installer packages, the Console bundle, the MCP standard, the gRPC contracts, every
SDK package, the database schema, the previous release to upgrade from, whether that upgrade migrates the schema, and
the digests of the gate plan and the release promise, which decide what counts as proof. It also holds the platform lock's digest, which existing receipts call the candidate ID.

Anyone can check a lock. The check derives it again from the trunk commit it names and refuses any difference:

```bash
python3 tools/candidate_lock_file.py verify --lock candidate-lock.json
```

A changed pin, gate plan or release promise needs a new lock.

The first release with a supported upgrade path is 2026.1-rc.3. Candidates up to it have `null` for the previous release
and for the schema change. A later candidate must have 2026.1-rc.3 or a newer release tagged before it, or no lock is
written.

## Run the driver

```bash
gh workflow run release-gates.yml --ref trunk -F candidate_lock=@candidate-lock.json
```

This installs nothing in AWS, and its verdict can never be proven. Add `-f live_aws=true` to install and break stacks
in the test account. That takes hours, costs money and needs the release owner's go-ahead.

With `live_aws` the driver runs `candidate-round.yml`, which derives the platform lock from trunk's manifest and
matrix. Trunk must therefore still carry the candidate's.

The driver does not start the tests of the candidate image. Their producers must have finished for this candidate; one
that is running again makes its case red. See `tools/promise_dispatch.py` and
[the release promise guide](../certification/RELEASE-PROMISE.md).

### Server CI must have run on the locked commit

`full-ci` and every `commit-evidence` case read honua-server's runs on exactly the locked server commit. Runs on other
commits are never looked at.

- For `full-ci`, a failed, cancelled or unfinished run on that commit is red, on any branch. A later pass or a re-run
  does not clear it: lock a commit whose full run is clean. The one exception is an affected run that a full run
  replaced before any job failed.
- A `commit-evidence` case is red when one of its own jobs did not pass in every attempt of every full trunk run.
- No full run on that commit is not proven.
- `full-ci` also needs the run to have been dispatched with this candidate's ID, because only then does it write a
  receipt. `ci.yml` writes one only for a run on the head of trunk.
- `commit-evidence` cases are dated by the start of their first job. They do not expire, because they test the exact commit.
- Dispatch it with `full_ci=true`. A dispatch without it can call itself full and still skip jobs that the cases need.

`commit-evidence` reads the jobs of those runs. The lock is what ties the commit to the candidate image.

| Case | Jobs of the full run |
|---|---|
| `server-test-shards` | every server test shard, and the summary that compares planned with executed shards |
| `api-surface` | the endpoint coverage and drift tests, and the API governance shards |
| `authorization-matrix` | the authorization matrix shard and the security and authorization shards |
| `aot-build` | the Native AOT build, and the measured amd64 and arm64 images |
| `format-and-protocol-conformance` | MCP, protocol profiles, GeoParquet and GeoArrow |

Pull request runs of PR Gate are not evidence: they test a merge that is not the candidate. The full run executes the
same shards. The image rows (`cite`, `aot-regression`, `aot-soak`, `security-regression`, `supply`, `sdk-contract`)
already name the candidate in their own receipts.

`previous-image-on-new-schema` reads `receipt.json` from the previous-image check of a `pr-gate.yml` dispatch on trunk
at the locked commit. If the lock names no previous release, the case is `no-earlier-release`: nothing ran, and the
verdict shows it as that and not as a pass. [The schema](../schemas/previous-image-compatibility.v1.schema.json) is the
contract. The image that ran must be the server of the lock's previous release, so a check against a nightly image is
red, and so is an image that refused to start.

Dispatch from trunk only. A run on a branch is red, and a branch that edits the driver proves nothing whatever it shows.

Do not re-run a driver run, whole or in part. A second attempt is always red.

### A fault case must show what it observed

A live fault case with a `fault` rule in the gate plan counts only if its result carries a `proof`. The proof holds observations
with their times. `tools/fault_proof.py` computes every conclusion from them, so a field such as "no write was lost" does not
exist and is refused. Every field below is required, and a missing one is red.

| Observation | What is computed | Red when |
|---|---|---|
| `install`: stack ID, creation time, parameters, and whether the database has a standby | The variant and size, read from the install and not from what the suite was asked to run | It is not the install that the rule names, or the parameters and the database disagree |
| `fault`: start, end, and its effect with source, ID and time. For some faults also the state shortly before it | How long it lasted, and that it was the planned fault | The effect is not the one that `losses` names for it, such as the stop code and exit code of a killed task. It was shorter than `minFaultSeconds`, or outside this driver run |
| `service`: samples at most 10 s apart, each with its requests and failures | Whether the product was well before, whether it failed during the fault, and when it was back for good | A request failed in the `baselineSeconds` before the fault: it was already failing. Recovery was slower than `recovery.maxSeconds`; any later failure moves the recovery. If recovery counts from the end of the fault, less than `failureShare` of the requests failed in any sample inside the fault |
| `reads`: the same for reads | The longest time without a good read | It is over `maxReadOutageSeconds`, or reads are not good at the end |
| `job`: ID, task, start, end, status | Whether the job on the lost task finished, and how long after the loss | It ended in any other way than `completed`. A clean failure does not count |
| `writes` and `stored`: each write with its ID, when it was sent and acknowledged, and the IDs found at the end | Which acknowledged writes were lost | One is missing. There must be an acknowledged write before, during and after the fault. With `writesStop`, an attempt during the fault is enough |
| `inbox`: the period that was read, the count and the messages | What the operator was told | The right cause is missing. There is no limit yet for how soon it must arrive |
| `event`: as the read-only route and as the agent tool return it | Whether both give the same event for this job | They differ, or the event does not say that the job finished |
| `manualSteps` and `repair`: each step, and the state before and after | Whether somebody helped, and whether the documented repair was needed and worked | Any other step was done, or the documented one was not |
| `newInstall`, after a restore: the same as `install` | Whether the repair made the install that answers now | It existed before the fault, or it is another variant |
| `checks`: what was counted, out of how many, and when | Each check of the rule | The count is over or under its limit, or too little was looked at. A check with `during` counts for the whole fault. Any other is taken when everything is back |

"Everything is back" is the latest of the end of the fault, the recovery and the end of the repair. The service, the reads and the
inbox are watched for 300 s after it.

The values under `unconfirmed` in a rule come from the documentation of AWS and the database. They are unconfirmed until the first
live run has shown them. `validate` refuses a case that has no `missing` but still lists one.

A rule has either `notice` or `event`. `event` is for a loss after which the job still finished in time and nothing was lost: the
operator is not disturbed, but a person or agent who asks can read the event. Every entry in `losses` needs its own observations.

**The limit of this check:** the verdict has no access to AWS. It can find a contradiction, but not an invented record that is
consistent throughout. Before the first `missing` of a fault case is removed, the verdict must read each value from the raw
responses of AWS and the server. A separate step with a read-only role collects them in the same driver run. A hash of
such a file is not enough, because it does not show that the value came from it.

A case with `missing` is not proven, whatever its result says, although its producer is built. Remove `missing` in the change
that builds the case. A case needs a measured recovery limit first, and no limit that is still listed as `provisional`.

**Zone loss is required of the High variant and blocks the release until it is proven.** One release ships both variants, so there
is one verdict. A Standard install cannot prove the case. The verdict repeats this and every other `limitation`.

The plan also repeats the pass rule of each case of the live failure suite, in `suite`. If the plan and the suite differ in any
part, the plan is refused, so change both in the same pull request. The injection and the evidence of the cause
are not repeated here. The tests of the suite hold them.

### One retry, only for a proven fault

A case that failed once stays red, whatever ran after it. The failure follows the server: a new candidate with
the same image digest or the same server source commit inherits it, so a rebuild does not start clean. `tools/attempt_rule.py` holds the rule.

Name the cause first. A fault of the product, the installer included, needs a new server source commit. A fault of the rig or of
AWS allows one new full run of the case, and the verdict then lists both runs, the fault and its evidence.

A record must prove the fault, and must explain everything that went wrong. What anyone says about it does not count.
Two records do:

- GitHub's step record shows that no job of the attempt ran a single step. Nothing was tested.
- The case result carries its `problems` and the `refusedCalls` that caused them: AWS calls refused to the test's own
  role, each with `called`, `code`, `at`, `refusal` and, if there is one, the `error`. Together they must explain
  `detail` and every problem word for word.
A second failure, a failure without such a record and a run cancelled after it began stay red for good. So does every live
case of a driver run that left no complete verdict. `full-ci` and the `commit-evidence` cases allow no retry at all.

A run that never began its work is not an attempt. Only GitHub's step record decides that: the run was cancelled before
any step ran, or its input check failed. A run that names no candidate says nothing either, and cannot prove anything.
The verdict lists each of these runs with who started it and the reason.

A fault in our own gate code has no such record yet, so it needs a new server source commit like a fault of the product.

Do not delete a run. A run number that is missing since 30 days before the candidate's source commit is red, because its
result is unknown. (GitHub lets a run be repeated for 30 days.) One case cannot be seen: if someone
deletes the newest run of a workflow, nothing shows it until that workflow runs again. One deleted run blocks every candidate
whose source commit is up to 30 days newer; only a candidate with a later source commit clears it. The verdict repeats both.

Other workflows test the server too, without a receipt of their own: honua-server's `rc2-rigor-producers.yml` and
`release-bundle.yml`, its separate CITE suites, the release train, and the train inside `nightly-certification.yml`. `alsoTestedBy` in
[the release promise](../certification/release-promise.v2.json) lists them for each producer workflow, with the jobs that
answer for the row (all of them if none is named). A failed job there fails the row (`tools/other_testers.py`). Each of these workflows must state
the server as `source <commit>`, with the image digest if it is known, in its run name or in a job name. A failed run that
names no server counts, unless its latest attempt began before the candidate's source commit existed. A scheduled or pushed
run in honua-server, and one on a `nightly-candidate/<sha>` tag there, tested the commit it ran at. `serverInJobs` marks a workflow that
builds another commit than the one it runs at: only a job name can say which, and a failed run without one counts. `serverPins` names the
file in which an SDK repository pins the server that its own scheduled and pushed runs test, or the workflow that uses
honua-server's conformance action, which has a lock of its own. A dispatched run can test any image, so it counts unless it
names another server, whatever branch or tag it ran on. Pull request runs do not count. A run that has not finished is
listed as not counted.

This list is kept by hand, so `server-testers.yml` checks it every day and after each change
(`tools/tester_scan.py`). It reads the workflows of this repository, honua-server and the SDKs, and fails while one that can
test a server is not named. It judges whole workflows, so check every job when you name one. It does not look into scripts,
composite actions or workflows of other repositories. After a rename, keep both file names listed for 30 days. The check also fails
when a listed job is in neither the latest run nor the file of its workflow, because a renamed job no longer counts. Put each workflow in one of three lists:

- `alsoTestedBy` of the row it answers for, with the jobs that test the server. Its run name or a job name must say
  `source <commit>`. Without that, a failed run on any branch counts against every candidate that is not newer.
- `testersOfPlannedCases`, with the case of the gate plan that will answer for it. The gate is not proven until then. `rc-release.yml`
  and `promote.yml` do not read the gate plan, so each entry is also a blocking limit there. The change that builds the case must
  move the entry, or `validate` fails.
- `notTesters`, with the reason why its failure says nothing about a candidate. Someone must be able to check the reason in the file.

`nightly-container-build.yml` also builds images for just-in-time compilation. Those jobs test and scan nothing, so they are not listed.

**No verdict is green and nothing is promoted** until the latest check on trunk passed, within two
days and on the same release promise. The verdict shows this as a blocking limit.

The same holds while an entry in `.trivyignore.yaml` or `.trivyignore`, or an ignore comment in a file of this repository,
hides a finding from the security scan of the `supply` row
(`tools/accepted_exceptions.py`). The verdict says how many exceptions are in use. It takes the largest number over all scans that name the
candidate, so once the list is empty, write a new lock.

Dispatch the driver only when none of its runs is active. A second dispatch is refused at once; it does not wait. Never
re-run it, in full or in part: a re-run starts no live job and its verdict is refused. Dispatch it again instead.

If GitHub refuses a read, the verdict is red and says which address could not be read.

### How long evidence counts

Each producer declares this in the contract, in exactly one of two fields. A contract in which a producer has neither, or
both, is refused, and no verdict is green.

| Field | Meaning | Who uses it |
|---|---|---|
| `"expiresAfterDays": 2` | Counts for two days | The rows `supply` and `security-open-high`: new vulnerabilities appear while the image stays the same |
| `"expiresAfterDays": 7` | Counts for seven days | Live AWS cases, `sdk-contract`, `exploratory` and the agent and SDK evaluations |
| `"boundTo": "serverDigest"` or `"sourceCommit"` | Does not expire, because it tested the exact image or commit | `cite`, `aot-regression`, `aot-soak`, `security-regression`, `agent-default-deny`, `other-conformance`, `full-ci` and all `commit-evidence` cases |

Only the producers in the last line may use `boundTo` (`MAY_BE_BOUND` in `tools/evidence_age.py`). A row in the release promise
stays valid only as long as GitHub keeps its receipt, which is 90 days at most.

Rows of the release promise declare it in `certification/release-promise.v2.json`, all other producers in
`certification/release-gates.v1.json`. The age counts for the whole `supply` row, so its SBOM is made again with the scan.

Evidence of either kind must have a date that is not in the future and not before the server's source commit. The
`window_days` input can only shorten `expiresAfterDays`.

## Read the verdict

The run summary shows the verdict and every case that did not pass, with the reason. `release-gates-verdict.json` in the run's
artifacts holds the same result with links to the runs that proved each case.

| Verdict | Meaning | Run |
|---|---|---|
| `proven` | Every planned case of all six gates passed for this candidate. Only `previous-image-on-new-schema` may be `no-earlier-release` instead | green |
| `red` | At least one case failed, or should have run and left no proof | red |
| `not-proven` | Nothing failed, but some case has no producer yet, was not run for this candidate, needed live AWS that was not requested, or passed on a row the release promise does not count yet | red |

When its producer was asked to run, a case is red if its job failed, was skipped, was cancelled or timed out, if its evidence is missing, unreadable
or names another candidate, or if it reports anything but a pass. "Blocked", "waived" and "expected failure" are
not passes.

The `install` case installs the qualification package with template defaults. The `every-template-condition` case runs
the canonical parameter packages ([`certification/parameter-packages.v1.json`](../certification/parameter-packages.v1.json))
through `.github/workflows/parameter-packages.yml` and `tools/parameter_packages.py` against the verified qualification
template: `preflight` checks that all 5 packages satisfy template rules and cover both branches of every
parameter-driven condition (including a customer default Cognito sign-in install without external OIDC overrides),
each package runs in its own matrix job with its own 1-hour chained AWS session and renewed teardown session, and
`merge` writes one fail-closed `case-results.json`. The customer package is checked by digest only, as the release
promise says.

The `other-conformance` case has its candidate-bound producer in `.github/workflows/other-conformance-suites.yml` and
fail-closed normalizer in `tools/other_conformance_suites.py`, covering the six remaining conformance suites (`edr`,
`coveragejson`, `geotiff`, `cng`, `ogc-api-building-block`, and `ogc-api-maps`) in local Docker containers without
live AWS or cloud credentials and emitting one `honua.gate-case-results/v1` artifact bound to `candidateLockSha256`.
It can be dispatched directly with `-F candidate_lock=@candidate-lock.json`, and any missing, failed, or
mismatched-candidate suite fails `other-conformance`. It remains `planned` (and not yet wired into
`release-gates.yml`) while `honua-server`'s `/api/v1/cloud-rasters/{id}/tiles/{tms}/{z}/{x}/{y}.tif` returns HTTP 400
(`Unsupported tile format 'tif'`) for the GeoTIFF suite's applicable `cloud-raster.get-tile.tiff` operation; once
`honua-server` resolves that gap and a live dispatch passes, wire `other-conformance-suites` into `release-gates.yml`
and mark it `built`.

### Parameter-packages `gate` environment variables and standing AWS resources

Beyond the shared `HONUA_GATE_CFN_ROLE_ARN`, `HONUA_GATE_ADMIN_EMAIL`, and `HONUA_GATE_OIDC_*` variables, the
`parameter-packages.yml` jobs read 27 `HONUA_GATE_PP_*` variables from the `gate` environment. If any variable is
missing or violates template rules, `preflight` fails closed before creating any stack.

| Package (Region) | Variable | Required standing resource and value constraints |
|---|---|---|
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_OPS_EMAIL` | Operations notification email address |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_SIGN_IN_EMAIL_SENDER` | Verified SES sender email identity in `us-east-1` |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_DOMAIN_NAMES` | Three comma-separated hostnames covered by the hosted zone (no existing A/AAAA/CNAME records) |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_HOSTED_ZONE_ID` | Same-account Route 53 public hosted zone ID for those three hostnames |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_WEBHOOK_SECRET_ARN` | Existing Secrets Manager secret ARN in `us-east-1` for feature-change webhooks |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_PERMISSIONS_BOUNDARY_ARN` | Existing IAM permissions boundary policy ARN in the gate account |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_KMS_KEY_ARN` | Existing customer-managed KMS key ARN in `us-east-1` (shared with cross-account backup destination) |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_CLOUDTRAIL_ARN` | Existing CloudTrail trail ARN in `us-east-1` |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_WRAPPING_KMS_KEY_ARNS` | Two comma-separated KMS key ARNs in `us-east-1` (Data Protection key, saved-connection key) |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_CONNECTION_DESTINATION` | AWS managed or customer prefix list ID (`pl-...`) in `us-east-1` |
| `production-strict-ha` (`us-east-1`) | `HONUA_GATE_PP_STRICT_COPY_TO_VAULT_ARN` | Existing AWS Backup vault ARN in another account (exercises `CrossAccountBackupCopy`) |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_OPS_EMAIL` | Operations notification email address |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_EXISTING_VPC_ID` | Standing VPC ID in `us-east-1` with NAT / private egress |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_EXISTING_SUBNET_IDS` | Two comma-separated private subnet IDs in that `us-east-1` VPC |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_WEB_ACL_ARN` | Existing CloudFront (`CLOUDFRONT`, `us-east-1`) WAFv2 Web ACL ARN |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_DOMAIN_NAMES` | Custom hostname covered by the ACM certificate (no `HostedZoneId`; `/healthz/ready` probed via `CloudFrontDomain` with TLS SNI and `Host`) |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_ACM_CERT_ARN` | Issued ACM certificate ARN in `us-east-1` covering `HONUA_GATE_PP_EXTERNAL_DOMAIN_NAMES` |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_OIDC_AUTHORITY` | External OIDC HTTPS authority URL for `us-east-1` |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_OIDC_CLIENT_ID` | External OIDC client ID |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_OIDC_CLIENT_SECRET_ARN` | Secrets Manager secret ARN in `us-east-1` holding the OIDC client secret |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_CONSOLE_BUNDLE_VERSION` | Published Console bundle version token (`ConsoleDeploy=false` path) |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_SERVER_IMAGE_URI` | Standing private ECR repository (`<account>.dkr.ecr.us-east-1.amazonaws.com/<repo>`, pinned to the locked candidate digest automatically) or exact digest-pinned ECR URI |
| `existing-vpc-oidc-waf` (`us-east-1`) | `HONUA_GATE_PP_EXTERNAL_COPY_TO_VAULT_ARN` | Existing same-account AWS Backup vault ARN (exercises same-account `BackupCopy`) |
| `restore-maintenance` (`us-east-1`) | `HONUA_GATE_PP_RESTORE_OPS_EMAIL` | Operations notification email address |
| `restore-maintenance` (`us-east-1`) | `HONUA_GATE_PP_RESTORE_WRAPPING_KMS_KEY_ARNS` | Two comma-separated KMS key ARNs in `us-east-1` matching the restore snapshot |
| `restore-maintenance` (`us-east-1`) | `HONUA_GATE_PP_RESTORE_SNAPSHOT_ID` | Standing RDS PostgreSQL snapshot identifier in `us-east-1` to restore from |
| `restore-maintenance` (`us-east-1`) | `HONUA_GATE_PP_RESTORE_SECRET_ARNS` | Two comma-separated Secrets Manager ARNs in `us-east-1` (database owner credentials, audit-chain key) |

### Parameter-packages cleanup and the 7-day Vault Lock window

- **One region:** every package installs in `us-east-1`, the only region the gate account roles allow. The reaper and
  `clean-gate-leftovers.yml` work there too. No gate tests an install in another region (#2099). Preflight
  therefore accepts `OpsEast` without its false branch and says so in its result. `UNTESTED_BRANCHES` in
  `tools/parameter_package_coverage.py` lists that one exception; any other branch no package reaches fails preflight.
- **Compliance-locked backup vault (`EnableVaultLock=true`):** `production-strict-ha` creates a retained AWS Backup
  vault with a 7-day `ChangeableForDays` compliance lock. `clean-gate-leftovers.yml` refuses locked vaults, and the
  lock becomes irreversible after 7 days. Within 7 days of each live `production-strict-ha` run, an operator must
  remove the lock with `aws backup delete-backup-vault-lock-configuration --region us-east-1 --backup-vault-name <vault>`
  and then delete the recovery points and vault with `clean-gate-leftovers.yml`.

`proven` is not permission to publish. The release promise also asks for the exploratory session and the count of open
high security findings, which are not gates here.

## Add a gate's missing part

[`certification/release-gates.v1.json`](../certification/release-gates.v1.json) lists every case of every gate and who
produces it. A `planned` producer says what is missing and is never counted, whatever evidence it leaves. To build one:

1. Add a job to `release-gates.yml` with the producer's name and add it to the verdict job's `needs`. A producer that
   uses live AWS runs only `if: inputs.live_aws && github.run_attempt == 1`, in the `gate` environment.
2. Have it upload `case-results.json`, and download that file to `evidence/<producer>/` in the verdict job:

   ```json
   {
     "schema": "honua.gate-case-results/v1",
     "producer": "live-failure-suite",
     "candidateLockSha256": "sha256:<the lock job's candidate_lock_sha256>",
     "cases": [{"id": "ecs_task_kill", "status": "passed", "detail": "",
               "evidence": "https://github.com/honua-io/<repository>/actions/runs/<id>", "observedAt": "2026-12-29T10:00:00Z",
               "tested": {"serverDigest": "sha256:<the server image that ran>"}}]
   }
   ```

   Report exactly the planned cases, each with the link of the workflow run that measured it. `observedAt` says when.
   `tested` names the server that was measured, not the one that was asked for. A producer with `boundTo` must name that
   field, and a result that names another server than the lock is red.
   This holds for every producer: a result that is not dated, in the future, or from before the candidate's server source
   commit was made is red. So is one that expired, see [How long evidence counts](#how-long-evidence-counts). So is a field not shown here or under the retry rule. A producer that only
   reads earlier runs may report `not-run`, which is not proven; from a live producer it is red. `passed` is the only
   passing status: a live failure case that ends in `expected_fail` has not kept the promise. The verdict does not open
   the link, so the producer answers for it. It must also check that the installed stack runs the locked server image
   and template before it names the lock.
3. Declare [how long its evidence counts](#how-long-evidence-counts). Set the producer's state to `built`, remove `missing`, and write a new lock. Dropping or moving a case also
   means editing the case list in `tools/test_release_gates.py`, so nobody weakens a gate in passing.

Each gate result and each case has a `receipt` field. It is null until gates sign receipts.

## Who can use the cloud role

A pull request cannot start the driver: `workflow_dispatch` is its only trigger. Only the `candidate-round` and
`parameter-packages` jobs may ask for an identity token, and only with `live_aws`. Every job that assumes a role runs
in the `gate` environment, which GitHub allows only for trunk. A branch that edits these files cannot enter that
environment, so it cannot obtain the environment's identity.
