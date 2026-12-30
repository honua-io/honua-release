# Release promise

`release-promise.v2.json` is the release contract. `tools/rc_gate_window.py` evaluates it for rc
admission from row receipts only: a workflow's colour never satisfies a row.

## Candidate identity

A candidate is one frozen `platform-lock.json`. The sha256 of its bytes is the candidate ID. The lock
pins six identities, and every receipt reports what it observed for the ones its row names
(`observes` in the contract):

| Identity | Read from the lock |
|---|---|
| `serverDigest` | `components.honua-server` image artifact `digest` |
| `installerSha` | `installer.revision` |
| `templateSha256` | `installer.package.templateSha256` (customer package) |
| `qualificationTemplateSha256` | `installer.qualificationPackage.templateSha256` (gate qualification package) |
| `consoleBundleSha256` | `components.honua-console` static-bundle artifact `sha256` |
| `sdkVersions` | coordinate to version of every SDK component artifact |

A lock that binds no value for an identity (absent, or the literal `pending`) fails every row that
observes it. `installer.package` and `installer.qualificationPackage` stay `pending` in
`platform-manifest.yaml` until the candidate freeze publishes both packages; pending or colliding
packages therefore fail all fresh-install rows.

## Rows

All fifteen rows are required for RC and GA.

| Row | Group | Producer | Can be waived |
|---|---|---|---|
| `install` | fresh install | `candidate-round.yml` (planned) | no |
| `journey-installed` | fresh install | `candidate-round.yml` (planned) | no |
| `clients-through-waf` | fresh install | `candidate-round.yml` (planned) | no |
| `runs-itself` | fresh install | `candidate-round.yml` (planned) | yes |
| `live-regression` | fresh install | `candidate-round.yml` (planned) | no |
| `exploratory` | fresh install | `exploratory-receipt.yml` (planned) | no |
| `full-ci` | candidate image | honua-server `ci.yml` | yes |
| `cite` | candidate image | honua-server `cite-evidence-report.yml` | yes |
| `aot-regression` | candidate image | `gate-rc2-aot-regression.yml` | yes |
| `aot-soak` | candidate image | `gate-rc2-aot-soak.yml` | yes |
| `security-regression` | candidate image | `gate-security-regression.yml` | yes |
| `agent-default-deny` | candidate image | `gate-agent-safety.yml` | yes |
| `sdk-contract` | candidate image | `gate-contract.yml` and `gate-contract-live.yml` | yes |
| `supply` | candidate image | `gate-sbom.yml` and `gate-security.yml` | yes |
| `security-open-high` | tracker count | manifest input from a trusted operator | no |

The fresh-install rows run on a Launch Stack installed from the candidate package with template
defaults (Small, ARM64) and the gate test identity provider; other sizes are not qualified for rc.3.
Sign-in through the template's default Cognito pool with an authenticator code is covered by the
recorded clean-account install on the rc.3 path, not by these rows.
`runs-itself` covers the ten fault rows of `produce-runs-itself-proof.yml`. Exploratory findings block only at P0 and P1; P2 findings ship
as known gaps in the notes.

A row whose producer `state` is `planned` stays in the contract and fails closed until its producer
is built. `tools/validate_platform.py` fails the required `validate` check when a `built` row names a
workflow that does not exist, or one with no successful trunk run in the last 30 days. That check
reads no receipts, so a live row is not an admitted one: `full-ci`, `cite` and `aot-soak` are live
there while their producers write no receipt that can pass (see
[Producer changes owed by honua-server](#producer-changes-owed-by-honua-server)).

## Receipts

Each producer runs on trunk (`workflow_dispatch`, `schedule`, `repository_dispatch` or `workflow_run`),
puts the candidate ID in its run name, and uploads a `release-promise-receipts` artifact with one file
per row at its root, named by `receipt` in the contract:

```json
{
  "schema": "honua.release-promise-receipt/v2",
  "row": "install",
  "candidateId": "sha256:<64 hexadecimal characters>",
  "executed": true,
  "checks": {"total": 14, "failed": 0},
  "status": "pass",
  "observedAt": "2026-12-10T10:30:00Z",
  "observed": {
    "serverDigest": "sha256:<64 hexadecimal characters>",
    "installerSha": "<40 hexadecimal characters>",
    "templateSha256": "sha256:<64 hexadecimal characters>",
    "qualificationTemplateSha256": "sha256:<64 hexadecimal characters>",
    "consoleBundleSha256": "sha256:<64 hexadecimal characters>"
  }
}
```

A row passes only when:

- every attempt that says something about the candidate's server passed, however long ago it ran: trunk runs of each
  producer workflow that name the candidate, failed runs of other candidates with the same server image or source commit (or
  with a server nobody can determine), and failed jobs of the
  workflows in the row's `alsoTestedBy`. No candidate is admitted until the daily check of that list
  passes ([the rule](../docs/RELEASE-GATES.md#one-retry-only-for-a-proven-fault)). The newest run that names the candidate ended inside the
  window. One failed attempt of the row may be followed by one retry, only for a proven fault of the rig; the report lists
  both, and every run that does not count ([the rule](../docs/RELEASE-GATES.md#one-retry-only-for-a-proven-fault)). The
  `full-ci` row is judged by commit instead, see below;
- its receipt names this candidate ID, records `executed: true`, a check total above zero and zero
  failed checks, and `status: "pass"`;
- `observedAt` falls inside that run;
- every observed identity equals the lock, and every identity the row observes is present.

`full-ci` counts the `ci.yml` runs on the candidate's own source commit, and all of them:

- runs on other commits never matter;
- one run on that commit that failed, was cancelled or is unfinished fails the row, and no later run or re-run
  clears it. A cancelled `CI affected` run in which no job failed is ignored, because `ci.yml` cancels it when a
  full run covers it. Every other partial run counts;
- with no full run on that commit, or none that names this candidate, the row is `NOT RUN`. That is not admissible
  either, but it says nothing failed.

A green run that uploads no receipt, a stub receipt, or a receipt for another candidate satisfies
nothing. Receipts never carry over between candidate IDs.

`security-open-high` is built on the lane host from the private tracker and passed to the evaluator
with `--security-summary` and the authenticated actor. It carries the common receipt fields plus
`openHighFindings`, which must be the integer zero. Never pass tracker titles, bodies or issue IDs.

## Rulings

`rulings.v1.json` is the only override, and CODEOWNERS routes every change to it to the owner:

```json
{"row": "aot-soak", "candidateId": "sha256:<64 hexadecimal characters>", "reason": "...", "ruledOn": "2026-12-10"}
```

A waiver names one row and one candidate ID; it is ignored for any other candidate. `install`,
`journey-installed`, `clients-through-waf`, `live-regression`, `exploratory` and `security-open-high`
cannot be waived: `validate` rejects such a waiver, and the evaluator refuses it and does not admit
the candidate. A waived row is reported as WAIVED, and the report lists every waiver.

## Running admission

`rc-release.yml` verifies the lock through `.github/actions/candidate-lock` and runs:

```bash
GH_TOKEN=... python3 tools/rc_gate_window.py --platform-lock-file candidate-lock/platform-lock.json \
  --out gate-window.json --markdown gate-window.md --enforce
```

Cross-repository producers need a token with Actions read access to those repositories. After
admission, the workflow refuses a `server_image_tag` whose digest, or a `server_sha`, differs from
the admitted lock. It publishes the manifest the lock was built from, not trunk's current one, and
refuses the release when the commit it would tag pins other components, client artifacts or installer.

## Running promotion

`promote.yml` evaluates the same contract through `tools/promotion_promises.py` before it publishes.
Producers run before the minting train adds its post-gate references, so their receipts name the
`qualification-lock.json` retained in the certified bundle, not the published `platform-lock.json`.
Promotion refuses a bundle whose two locks bind different identities or honua-server commits, then
enforces every row on the qualification lock. It evaluates the `security-open-high` receipt from the
newest founder-dispatched `gate-release-promise.yml` run for that candidate again.

Promotion runs the burn-in readiness check (`docs/BURN-IN-PROMOTION.md`) first. Every evidence class
that check requires is uploaded by the minting train, the only producer `tools/fetch_promotion_evidence.py`
trusts; `tools/test_promotion_class_producers.py` requires that of each class. The check no longer
requires `genuine-model-journey`, `update-rollback` or `cite` (founder ruling, 20 December 2026): the
v2 rows `cite` and `journey-installed` are enforced here instead.

Promotion is still refused for every candidate, for two reasons this change does not remove:

- The minting train writes the `ecs-certification` receipt as `blocked` until a producer retains the
  candidate-bound PostgreSQL ECS workflow proof (honua-release#65), and a lock is not minted without a
  passing receipt for it.
- The six fresh-install rows have `planned` producers, and `full-ci`, `cite` and `aot-soak` write no
  receipt that can pass (see [Producer changes owed by honua-server](#producer-changes-owed-by-honua-server)).

### Producing a minted candidate's receipts

A nightly-minted lock is derived from the snapshot commit the night pushed to
`refs/nightly-candidates/<sha>`, not from trunk's manifest, so its producers must be told that commit.
The night's `protocol_ledger` job prints it in its summary. Every producer takes it as `candidate_ref`:
`.github/actions/candidate-input` checks the snapshot's trunk lineage and replaces the checkout's manifest
and matrix before anything reads them. This keeps working when trunk's pins move during the burn.

1. Dispatch `dispatch-promise-producers.yml` with `candidate_ref`. It starts `gate-contract.yml`,
   `gate-contract-live.yml`, `gate-security.yml`, `gate-agent-safety.yml` and
   `gate-security-regression.yml`, and prints the `platform_lock_digest` it derived. That digest must be
   the sha256 of the bundle's `qualification-lock.json`. The run fails if a busy producer was skipped;
   dispatch that producer again with `only`.
2. Dispatch the others with the same `candidate_ref` and `platform_lock_digest`: `candidate-round.yml`,
   then `exploratory-receipt.yml` after the session; `gate-rc2-aot-regression.yml` and
   `gate-rc2-aot-soak.yml` with the honua-server proof run; and `gate-sbom.yml` with
   `enforcement=strict`, `lock_digest` and the minting run as `lock_run_id`.
3. The founder dispatches `gate-release-promise.yml` with the minting run as `lock_run_id` and the
   security summary.

The honua-server rows (`full-ci`, `cite`) are produced in that repository and do not yet write
receipts (see [Producer changes owed by honua-server](#producer-changes-owed-by-honua-server)). A candidate frozen with
`freeze_only` has no snapshot: its producers read trunk's manifest, so trunk's pins must not move until its
receipts exist.

## Producer notes: the candidate round

`candidate-round.yml` measures `install`, `journey-installed`, `clients-through-waf`,
`live-regression` and `runs-itself` for one candidate ID, given on dispatch or regenerated from the
trunk manifest on its weekly schedule. Its first job regenerates the qualification lock from the
checked-out manifest, or from the snapshot `candidate_ref` names, and refuses bytes whose sha256 is not the candidate ID; the server image,
the installer commit and the Console commit whose journey runs come from that lock.

1. `install` calls `produce-launch-stack-proof.yml` with `keep_stack`. It verifies both the
   customer package (`installer.package`) and the distinct qualification package
   (`installer.qualificationPackage`), installs the gate stack from the qualification package's
   `deploy.yaml` with its defaults and the Console bundle both packages carry, runs the same image,
   Hardened, Redis-off and HTTPS checks as the standalone proof, and leaves the ready stack running.
   It records the identities it verified and installed (`observed.json`: image digest, installer
   commit, customer `templateSha256`, deployed `qualificationTemplateSha256`, and the verified
   `console.zip` sha256 after fetching and hashing the Console assets served by the stack against
   the package archive and both `manifest.json` files) and registers the stack's sign-in callback
   with the gate test identity provider. The qualification template identity is recorded only when
   the body CloudFormation returns for the stack is the qualification package file: byte-equal for a
   string body, or for a JSON object equal to the file parsed as JSON; any other body fails the
   install job.
2. `journey-installed` (`gate-journey.yml`), `clients-through-waf` (`gate-installed-clients.yml`)
   and `live-regression` (`live-round.yml`) run on that stack in parallel. Each job signs in as the
   stack's test operator through the stack's own sign-in flow and, where it needs one, mints an
   admin API key named for the run that expires within four hours and is revoked when the job ends.
   A key never leaves the job that minted it, because GitHub drops a masked job output; the
   stack's sealed administrator credential is never read. The cloud credentials are dropped before
   the clients or the browser run. The journey receipt names its Console commit (`consoleSha`); a commit
   other than the lock's, or fewer checks than the row's criterion lists, fails the row.
3. `runs-itself` calls `produce-runs-itself-proof.yml` on its own fresh stack set installed from the
   same lock-bound qualification package (`installer.qualificationPackage`) at the same time. Before
   running faults it verifies each stack's original CloudFormation template body against the
   verified qualification package file and records `qualificationTemplateSha256` in its proof; its
   receipt reports only the identities its own proof records.
4. `stack-receipts` writes the four stack rows' receipts (`tools/round_receipts.py`). Only a row job
   that succeeded hands its result file to its receipt; any other outcome is an executed row with its
   checks failed. The install receipt probes readiness ten minutes or more after the stack was ready.
5. `teardown` deletes the round stack (`tools/reap_gate_stacks.py --stack`, which accepts only the
   stack whose `HonuaGateAttempt` tag is this run's). It runs whatever the rows did and lowers
   deletion protection through the template's own parameters as the reaper does: `DeletionProtection=false`
   alone, or `Protection=Watch` with `DatabaseDeletionProtection=false` on a template without that input.
   A stack from the customer installer package keeps its `honua-protection-<stack-uuid>` CloudTrail trail
   and the trail's bucket on delete; the teardown stops and deletes the trail, empties every version
   from the bucket and deletes it with its policy. It then looks for everything else the deleted stack left
   (resources CloudFormation skipped, database snapshots, buckets, log groups, secrets and keys) and lists
   each entry with its type and logical id. What the template documents as kept is accepted; any other
   entry, and any read that AWS refuses or throttles, makes the teardown red. The Launch Stack and
   Runs-Itself proofs apply the same check. If AWS refuses to remove the trail or its bucket, the teardown
   is red and names both. `reap-gate-stacks.yml` deletes a gate stack a cancelled runner left behind after six
   hours, with the same cleanup. A re-run teardown and the hourly reaper also remove
   the trail of a run stack deleted in the last 24 hours, so a failed removal is retried.
6. `promise-receipts` adds the Runs-Itself receipt and uploads `release-promise-receipts`.

A round is not re-run: its stack is gone once the first attempt ends, so the receipt jobs refuse a
second attempt. Dispatch a new round instead.

Candidate freeze in `honua-marketplace` publishes two distinct immutable packages from the pinned
`installer.sha` commit and records both `{url, manifestSha256, templateSha256}` blocks in
`platform-manifest.yaml`:

- `installer.package`: the customer package (no fault switch, no gate IAM permissions boundary,
  customer CloudTrail retention).
- `installer.qualificationPackage`: the gate qualification copy built from the same commit,
  `console.zip` bundle and server image pin, with the Runs-Itself fault switch
  (`--qualification-faults`), the gate IAM permissions boundary on every `AWS::IAM::Role` via
  `Fn::Sub` (`arn:${AWS::Partition}:iam::${AWS::AccountId}:policy/HonuaGateWorkloadBoundary`,
  keeping account IDs out of the public template), and CloudTrail `DeletionPolicy`/`UpdateReplacePolicy`
  set to `Delete`.

Both `produce-launch-stack-proof.yml` and `produce-runs-itself-proof.yml` verify the candidate
package prefix through `tools/installer_package.py` without credentials: `manifest.json` must hash
to `manifestSha256`, and both `manifest.json` and `deploy.yaml` must give `templateSha256`. While
any required pin is `pending`, or if `installer.package` and `installer.qualificationPackage` share
the same URL or template hash, verification fails before any network call. The same holds unless the
qualification URL is the customer prefix with `-qualification` added to its version. Before the Launch Stack
proof takes credentials, `tools/verify_qualification_package.py` runs the installer's own scripts at the
lock's `installer.revision` on the published customer template and requires the published qualification template
to be the result; every other file hash in the two `manifest.json` files must be equal. The gates pass their own
server image to every stack, so the image a customer gets by default is compared instead: the
`Mappings.Published.Server.Image` of each package's `deploy.yaml` must name a repository in
`SERVER_REPOSITORIES` and the digest of `components.honua-server`, and the `ServerImageUri` default
that would replace it must be empty. The install receipt repeats that comparison for both packages
with the digest the stack ran. A dispatch to
`produce-launch-stack-proof.yml` that names an https `template_url` installs that template instead
and uploads no proof, and a kept stack refuses the override.

Both producers check out the installer at the lock's `installer.revision` unless the dispatch names another
commit, record the installer commit and the qualification template hash of the stack in the proof, and
upload the regenerated `platform-lock.json` beside it. `gate-launch-stack.yml` and `gate-runs-itself.yml`
accept a proof only with that lock, when its sha256 is the candidate ID and its `installer.revision` and
`installer.qualificationPackage.templateSha256` are the recorded ones.

The round's stack takes the template defaults, the watchdog mode included, so the watchdog may restart
the server or start the database after three failed minutes, as it would for a customer. Beside the
server image and the operator's address, which every install names, it sets the `honua-gate` name prefix
that the gate permissions are limited to and one other parameter: it signs in through the gate test
identity provider (`IdentityProvider=External`), because a stack with its own Cognito user pool
invites its operator by email and the gate holds no way to read that invitation. That provider asks
for no second factor, so the journey signs in without an authenticator code. The recorded
clean-account install on the rc.3 path covers the Cognito default and its authenticator sign-in.

`exploratory-receipt.yml` writes the `exploratory` receipt after a recorded session of at least 90
minutes on a round's installed stack. The dispatch names the session record and that round's run,
whose recorded install identities the receipt reports. Dispatch that round with
`exploration_minutes` (up to 240) to keep its stack for the session before teardown. The record is a honua-io issue, or a comment
on that issue, whose text names the full candidate ID and states `Session minutes: <n>`, the tester's
own statement of the session's length. Open P0 and P1 issues labelled
`found-in/<first 12 hexadecimal characters of the candidate ID>` in any honua-io repository are
failed checks; only their count is written. The search counts only when its token sees every
repository in the organization and GitHub reports it complete.

## Producer notes: the candidate image rows

`tools/image_row_receipt.py` writes the receipt of every candidate-image row this repository produces.
Each gate passes it the result files it wrote and the image digest it tested. The tool regenerates the
lock from the checked-out manifest, or the snapshot `candidate_ref` names, and refuses bytes whose sha256 is not the candidate ID. A missing
result file, a candidate mismatch or a zero count is a failed check, so a green gate run can still carry
a failing receipt.

- `serverDigest` is reported only when every digest the gate tested is the pinned index, or is that
  index's child for the architecture according to the registry.
- `gate-contract.yml` reads source, not the image. It reports `serverDigest` only when both images'
  revision label is the pinned honua-server commit.
- `sdkVersions` comes from registry bytes checked against the manifest pins (`gate-contract.yml`) or
  from the packages `gate-installed-clients.yml` installed (`gate-contract-live.yml`). Both hash the
  published schema index.
- `gate-contract-live.yml` requires a passing `import`, `publish` and `query` step run by the client
  classes of each of the .NET, Python and JS SDKs. The `honua` command line ships in the SDK packages but
  does not count. All three SDK drivers (`npm-sdk`, `pypi-sdk`, `nuget-sdk`) run `import` in
  `sdk-admin-lifecycle`.
- `gate-rc2-aot-soak.yml` reads `architecture` and `platformDigest` from the soak proof, which the
  honua-server producer does not write yet, so `aot-soak` fails for every candidate until it does.
- `gate-rc2-aot-regression.yml` and `gate-rc2-aot-soak.yml` need a honua-server proof run.
  `aot-gate-evidence.yml` makes that run for trunk's pins every Monday and starts both gates with it; an
  operator dispatches it after a pin change, and dispatches the gates directly for a candidate snapshot.
- `gate-sbom.yml` needs a frozen lock run, so an operator dispatches it. `dispatch-promise-producers.yml`
  starts the others daily and whenever the pins change.

## Producer changes owed by honua-server

These rows fail for every candidate until honua-server changes its producers. This repository cannot
make them pass.

- `full-ci` (`ci.yml`): accept the candidate ID on dispatch and put it in the run name, then upload a
  `release-promise-receipts` artifact with `full-ci.json` at its root. `checks.total` counts the
  certification lanes that ran, `checks.failed` those that did not conclude success, and
  `observed.serverDigest` is the image index digest built from the candidate source commit.
- `cite` (`cite-evidence-report.yml`): the same, with `cite.json`. `checks.total` counts the CITE tests
  executed, `checks.failed` counts failed and skipped tests, and `observed.serverDigest` is the index
  digest of the image the suites ran against.
- `aot-soak` (`scripts/ci/emit_rc2_rigor_proof.py`, `build_aot_soak_proof`, run by
  `rc2-rigor-producers.yml`): add `architecture` (`amd64` or `arm64`, the platform the soak ran) and
  `platformDigest` (that platform's child manifest digest of the candidate index, resolved the way the
  AOT regression proof resolves each architecture's `platformDigest`).

## Producer notes: agent-default-deny

`gate-agent-safety.yml` (`tools/agent_safety_gate.py`) implements `security-agent-default-deny`
without an installed stack. It boots the exact candidate image@digest with the e2e compose harness
and mints an agent-kind API key. As that agent it submits every operation that the candidate's
catalog marks other than read-only, and each one must come back as a proposal awaiting approval.
Publishing a map has no catalog operation, so the agent calls the MCP tool `honua_publish_map`
(fixtures `mcpToolCalls`) and must get the same answer; the publication registry is part of the
administrator state below. It then calls every mutating route in the candidate's admin OpenAPI document, on the candidate's
committed agent route rule list and on its governed change-route inventory
(`agent-change-routes.txt`, every state-changing admin, Console and administrator-only route). An
inventory route the walk never called, or a candidate revision without the inventory, leaves the row
unchecked. A route without its own agent rule must answer 403. A route with its own rule must not
succeed unless the rule says it changes nothing. Each proposal must name the agent as
`requestedByAgent`, each refusal must be in the audit trail under the agent actor, and the
administrator state read before the walk must be unchanged. Parameters an operation needs before its
policy decision come from `certification/agent-safety/operation-fixtures.json`, filled from the
state `tools/agent_safety_seed.py` creates with the administrator key. An operation that never
reaches the decision leaves the row failing. A route with its own rule counts only when its answer
shows the rule decided (403, an `operator.agent.*` reference or a proposal). A documented or
inventory route the candidate does not map counts only when the fixtures give the reason. Sign-in
routes under `/admin/auth/` are listed, not judged. Fixture `probes` send further requests to a
route whose rule refuses only some changes, such as an edit of content another person owns. The
route scope is the union of those three lists. When the state check fails,
`agent-safety-report.json` `stateDiff` names the items added, removed or modified in each changed
snapshot. Protocol data-edit routes outside the governed set (OGC Features transactions, GeoServices
`applyEdits`, WFS-T) and GP job submission follow their layer and process grants and are outside
this row; the receipt's `scope` field says so.

## v1

`release-promise.v1.json` is kept as history until its remaining Python consumers migrate to v2 or
are retired. RC admission (`rc-release.yml` / `tools/rc_gate_window.py`) evaluates only
`release-promise.v2.json`.

The AI guardrails pack of an rc is proven from the report that admitted it (`gate-window.json`):
`tools/ai_compliance_admission.py` maps each promise row the compliance matrix names to the v2 row
whose receipt covers it and the assertions that receipt proves. A waived row, a receipt older than
`windowDays` and an assertion the v2 row does not prove are not evidence.
`security-whitehat` has no v2 row, so control `HONUA-AI-014` fails and `rc-release.yml` stays red
until a ruling gives the white-hat review a v2 row or changes what that control claims.

Before deleting `certification/release-promise.v1.json`, retire or migrate these referencing files:

- `tools/release_promise.py` and `tools/test_release_promise.py`
- `tools/release_outcomes.py`
- `tools/authenticated_producers.py`
- `tools/promise_dispatch.py`
- `tools/ai_compliance_gate.py`
- `tools/ga_capabilities.py`
- `tools/test_security_private_summary.py`
