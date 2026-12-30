# Upgrading a Honua deployment between releases

The required GA upgrade gate runs the Docker Compose forward upgrade and candidate restart in
section 6. Helm remains Preview. The `kind-upgrade` cells discover release artifacts and record
whether the selected pair can enter runtime qualification. They report `blocked` until a retained
managed PostgreSQL restore proof is available. See the [server upgrade and rollback guide](https://github.com/honua-io/honua-server/blob/trunk/docs/guides/deploy/upgrade-and-rollback.md)
and [founder decision D9](https://github.com/honua-io/honua-release/issues/950).

For 2026.1, the [release cut scope](RELEASE-CUT-CHECKLIST.md) limits production
certification to AWS ECS on Fargate ARM64 via the Launch Stack. Compose remains a local
evaluation path. The Helm examples apply to releases that publish a compatible chart.
2026.1 publishes no Helm chart.

**2026.1 GA qualification baseline.** The Compose upgrade gate requires the published rc.2
server image, resolved by immutable digest, as the source for every candidate that can be promoted
to `2026.1.0`: the `2026.1-rc.N` labels the release train produces, and `2026.1.0` itself. Both
`2026.1.0-rc.2` and legacy `2026.1-rc.2` release tags are accepted, with optional `honua-` prefixes.
Earlier RCs, later RCs and nightly images cannot substitute for that baseline. This selection
rule alone does not establish a supported upgrade: retain passing candidate-bound forward
upgrade evidence before certifying the pair. The candidate container must report `2026.1.0`
from the admin capabilities endpoint, and its pulled image must carry the same
`org.opencontainers.image.version` label. Missing or mismatched versions fail admission,
even when the upgrade itself succeeds. The receipt records both observations and verifies
that they came from the selected Compose `linux/amd64` candidate image. This check covers the server; it
does not certify Console, CLI or documentation version surfaces.

## 1. Identify the exact release artefacts

Take every reference from the release, never from a floating tag:

- **Server image.** Use the digest in the release's `finalized-manifest.yaml` (and its signed
  `platform-lock.json` once releases carry one), for example
  `ghcr.io/honua-io/honua-server@sha256:…`. Deploy by digest.
  Note: `2026.1-rc.2` attaches `platform-manifest.yaml` instead of `finalized-manifest.yaml`
  (`rc-release.yml` attaches `finalized-manifest.yaml` for later cuts).
- **Chart.** Use the `honua-helm` revision the same manifest pins (`components.honua-helm.sha`).
- **Schema.** Use `components.honua-server.dbSchema`, the migration number the release requires.

**2026.1 note.** The `honua-2026.1` GitHub release is a published **pre-release snapshot**, not a
GA cut. Its notes name the tag `ghcr.io/honua-io/honua-server:nightly-aot-f897700`, and **that
tag has since moved** (honua-release#776). Deploy only the digest its `finalized-manifest.yaml`
recorded: `ghcr.io/honua-io/honua-server@sha256:78e3088d64d832d3e2752c87d80bfcad201b414f4525989ca5d9a242cd5fee8a`
(schema 106, chart `4c0a5d2d`). GHCR has no release-named tag for it.

## 2. Back up the database

Take a backup before every upgrade. Use `pg_dump -Fc -d honua -f pre-upgrade.dump` or configure
`Database__MigrationSafety__BackupCommand`. The pre-upgrade backup is the only rollback path
across a contract migration or onto an image older than schema 135 (section 5).

For a managed PostgreSQL production deployment, retain the wrapping keys and versions needed
by the backup. Confirm the restored workloads' identities can access them. Before any production
server or worker starts against the restored database, run the restore preflight and invalidate
all outstanding operation credential references. Follow the [server backup and restore runbook](https://github.com/honua-io/honua-server/blob/trunk/docs/guides/deploy/backup-and-restore.md).

## 3. Upgrade

**AWS Launch Stack (2026.1 production target).** 2026.1 deploys on AWS ECS Fargate ARM64 with
RDS PostGIS and zero Redis through the Launch Stack CloudFormation template. Back up the RDS
instance with an explicit snapshot before updating. Update the stack via a CloudFormation change
set targeting the new candidate template and immutable ARM64 server image digest, inspect the
change set for unintended database or storage replacements, then execute it. Never downgrade
the server image across reader-incompatible migrations; restore the pre-upgrade RDS snapshot
with the matching prior artifacts instead.

**Helm (releases that publish a compatible chart; 2026.1 publishes no chart).**

```sh
helm upgrade honua <chart-at-release-sha> \
  --set image.repository=ghcr.io/honua-io/honua-server --set image.tag='' \
  --set image.digest=sha256:<release digest> -f your-values.yaml --wait
```

**Contract-phase migrations need a one-shot approval.** From 2026.1 to the next release, the
migrations include reviewed contract scripts (for example `106_RetainAlertEvidenceAfterRuleDeletion`,
`108`, `109`, `111`, `115` and `124`). With `Database:MigrationSafety:ContractApplyPolicy=Gate` on
an existing database, the new server refuses to apply them unattended. The pod logs a typed refusal
that names the scripts and prints a nonce bound to exactly those scripts:

```
Migration safety gate blocked pending contract-phase migration(s) on an existing database: …
… then set 'HONUA_APPROVE_CONTRACT_MIGRATIONS=<nonce>' to apply them …
```

1. Read the nonce from the pod log:
   `kubectl logs -l app.kubernetes.io/instance=honua | grep -o 'HONUA_APPROVE_CONTRACT_MIGRATIONS=[0-9a-f]*'`.
2. Review the scripts. `GET /api/v1/admin/deploy/preflight` and
   `GET /api/v1/admin/observability/migrations` on a running server list them.
3. Upgrade again with the approval:
   `helm upgrade … --set-string config.env.HONUA_APPROVE_CONTRACT_MIGRATIONS=<nonce>`.

The nonce approves only those scripts. A later contract migration needs a new review and a new
nonce. An expected first refusal names the scripts and returns `contract-approval-required`.

**Migrate-only (out of band).** Releases that contain honua-server#6479 accept
`HONUA_MIGRATE_ONLY=true`. The server applies the migrations under the same gates (nonce, backup
hook, preflight), prints one `honua.migrate-only/v1` JSON line and exits with a typed code: `0`
done, `5` contract approval required (the line carries the nonce), `7` backup failed, and `8`
schema newer than binary. Run it as a one-shot Job or `docker compose run`, then serve with
`HONUA_SKIP_MIGRATIONS=true`.

## 4. Verify

Check the following after the upgrade:

- `public.schema_versions` advanced, and the highest script equals the release's `dbSchema`.
- `/healthz/ready` is healthy, and for releases that ship a Helm chart, `helm test` passes.
- Verify that GeoServices queries still return the expected rows for your own data.

## 5. Roll back: the boundary

An image rollback (`helm rollback`) keeps the migrated database. Whether the older image may
serve it depends on that image.

**`honua-2026.1` is not a safe rollback target across any migration, and the only safe way back to 2026.1 is restoring the backup taken before the upgrade.** Its server image (honua-server
`f897700`, schema 106) predates the schema-reader guard (honua-server#5333), so it starts on any
newer schema, including contract-phase migrations, and serves with no refusal
(honua-server#6484). There is no release-named immutable tag for that image yet
(honua-release#776). When the restore needs the 2026.1 server, pin the digest recorded in that
release's `finalized-manifest.yaml`
(`ghcr.io/honua-io/honua-server@sha256:78e3088d64d832d3e2752c87d80bfcad201b414f4525989ca5d9a242cd5fee8a`).
Do not pull `nightly-aot-f897700`; that tag has moved.

Roll back only to images that include the schema-reader guard: schema 135 or later for additive
migrations, and never across a contract-phase migration without a restore.

- **Older image at schema 135 or later** (honua-server#6478). It starts on a database migrated by a
  newer image only when every migration it does not ship is expand-only, and when it can verify
  that itself. Otherwise it refuses. A migration marked `-- honua:reader-incompatible` refuses
  with the typed error `declared reader-incompatible, not expand`. That refusal is a documented
  boundary only when every refused script carries that reason, the server rollback note names
  that script, and the script carries `-- honua:compatibility-review`. Restore the pre-upgrade
  backup, and the prior image must serve the seeded rows. A mixed reason, a longer name in the
  note, or a refused script the note does not name fails the gate.
- **Older image below schema 135 that still has the schema-reader guard.** It refuses **any**
  migration it does not ship. It fails startup with the typed `schema_reader_incompatible` error
  and never serves silently. This does not include 2026.1, which has no guard.
- **Across an approved contract migration.** No older image can serve the narrowed schema
  correctly. Restore the pre-upgrade backup.

Older Kind receipts used an unrecognised journal entry to check the prior image's schema guard.
In those receipts, `rollback-target-ineligible` records an unsafe prior image even when a separate
restore succeeded and produced `restoreVerified`. The current Kind job publishes admission
receipts as described below.

For a guarded image below schema 135 or after an approved contract migration, stop all affected
workloads and restore the pre-upgrade backup into a fresh database. Complete the restore checks in
section 2 before starting the prior image, then confirm it serves the restored data. Check the
expected typed schema error when qualifying a refusal. For images at schema 135 or later, also
verify that compatible expand-only migrations remain readable.

## 6. Docker Compose (GA): forward upgrade and candidate restart

The required `compose-upgrade` job of `gate-upgrade` runs exactly these steps on a GitHub-hosted
x86_64 runner (`e2e/harness/upgrade-chaos.sh`, scenario `compose-upgrade-rollback`, on
`e2e/harness/compose.candidate.yml`). Use the customer quickstart
`compose.yaml` ([CUSTOMER-INSTALL.md](CUSTOMER-INSTALL.md)) for installed package qualification; its
server service is named `honua` instead of `server`. The harness topology does not certify the
shipped package. Sections 1, 2 and 4 apply; the older-image compatibility probes in section 5 are
not GA acceptance criteria. The Compose upgrade gate runner is `x86_64` and pulls `linux/amd64` images;
2026.1 production deployments target AWS ECS on Fargate ARM64 (`linux/arm64`).

1. **Record the image you run now.** Retain it with the pre-upgrade backup. Read it from your `compose.yaml`
   or `.env` (`HONUA_SERVER_IMAGE=ghcr.io/honua-io/honua-server@sha256:…`), never from a tag.
2. **Pull the new digest.** Take it from the release (section 1) and pull the `linux/amd64` image for
   this Compose path before you stop
   anything: `docker pull --platform linux/amd64 ghcr.io/honua-io/honua-server@sha256:<new>`.
3. **Back up the database** (mandatory, section 2):
   `docker compose exec -T db pg_dump -U honua -d honua -Fc > pre-upgrade.dump`.
   Check that the file is not empty. Keep it until the new release has served for a while.
4. **Migrate.** Set `HONUA_SERVER_IMAGE` to the new digest and recreate only the server:
   `docker compose up -d --wait --force-recreate --no-deps honua`. The server applies its migrations
   at startup. If the release contains reviewed contract-phase migrations, the container exits with
   the typed refusal from section 3; read the nonce with
   `docker compose logs honua | grep -o 'HONUA_APPROVE_CONTRACT_MIGRATIONS=[0-9a-f]*'`, review the
   scripts, add `HONUA_APPROVE_CONTRACT_MIGRATIONS: "<nonce>"` to the server's `environment` (an
   override file works), and recreate the server again. Remove the approval afterwards; it is one-shot.
   Releases with honua-server#6479 can migrate out of band first with
   `docker compose run --rm -e HONUA_MIGRATE_ONLY=true honua`.
5. **Verify** (section 4): `/healthz/ready` answers 200, `public.schema_versions` gained rows and its
   highest script equals the release's `dbSchema`
   (`docker compose exec -T db psql -U honua -d honua -Atc "SELECT max(scriptname) FROM public.schema_versions"`),
   and your own data still serves.
6. **Restart the candidate.** Keep `HONUA_SERVER_IMAGE` at the candidate digest and run
   `docker compose stop honua` followed by `docker compose up -d --wait --no-deps honua`.
   Require readiness, the same candidate identity, unchanged migration journal and seeded rows,
   and working saved services, maps, connections and API keys. Already applied migrations must
   not alter these resources on startup.
7. **Recover separately if needed.** Stop the failed candidate and choose a reviewed fix forward
   or restore the pre-upgrade backup into a separate database with its matching immutable
   artifacts. Never start the prior image against the migrated database. Verify the restored
   data and credentials before directing traffic to the recovered installation.

**What the gate asserts, and what fails it.** The `compose-upgrade` cell installs the prior on a
fresh database, seeds data and resources, takes a mandatory backup, upgrades to the candidate
(answering a contract-migration refusal with its nonce), and requires the journal to advance
with every prior entry kept. The schema must equal the candidate's declared `dbSchema`, and
seeded rows (`e2e_src_fs`=2, `maui_zoning`=12) must retain their checksums. It restarts the
candidate, requires readiness and an unchanged journal and rows, and repeats the published
service, map and credential checks. The running container must match the expected
`linux/amd64` digest at install, upgrade and restart. The receipt is
`compose-upgrade-receipt.json` (`honua.upgrade-compose-receipt/v1`, `certification.verdict:
required`) in the `upgrade-compose-evidence-normal` artifact. The cell passes only when
`forwardEvidence` and the version, credential, map, service and vocabulary evidence all pass;
`unprovenChecks` names each one that did not. An absent backup, identity mismatch, failed restart or changed resource fails admission.
The legacy scenario name `compose-upgrade-rollback` remains for receipt consumers only.

**Which release is "prior".** For a `2026.1-rc.N` or `2026.1.0` candidate the resolver requires the published
`2026.1.0-rc.2` release (legacy `2026.1-rc.2` spelling is accepted) and its immutable server
digest. Draft releases, another RC, nightly substitutes and an image equal to the candidate
are refused. Missing published rc.2 evidence blocks qualification. Other release lines use the
newest published RC, else a nightly baseline, and need the same preservation evidence. Once a
platform release is promoted, neither can stand in for it and the pair is refused.
See [GA-UPGRADE-QUALIFICATION.md](GA-UPGRADE-QUALIFICATION.md) for the installed quickstart
and platform-version evidence required in addition to this Compose receipt.

**Historical rc.1 proof (legacy).** `gate-compose-ga-rc1` (retired/historical workflow, not part of `e2e-cloud-aws`)
installs the server image the `2026.1-rc.1` release notes publish, and refuses to run if that digest
no longer matches the pin in `tools/compose_ga_rc1_gate.py`. It loads the real e2e seed, upgrades to
a newer trunk build (a supplied digest, or a JIT image built from honua-server trunk when none is
published), verifies the journal and the seed, restarts the candidate, verifies again, then runs
`partial-migration-failure` so the candidate runner is interrupted inside a real pending migration.
The receipt is `compose-ga-rc1-receipt.json` (`honua.compose-ga-rc1-receipt/v2`). This does not
replace the `compose-upgrade` cell above.

**Negative control.** On the schedule a second cell, `negative-control`, runs the same lifecycle with
`COMPOSE_UPGRADE_FAULT=drop-seed-rows` and passes only if the gate's own assertion ("seeded rows did
not survive the upgrade") fails the harness. The harness also supports `journal-stall` and
`restart-journal-change` and `restart-row-change`; `e2e/test_upgrade_chaos.py` proves
each fails through its own assertion.

## 7. AWS ECS (GA) and Lambda (Preview)

Founder re-tier 2026-10-25: only the `aws-ecs` cells are GA. Lambda (`aws-serverless`) can still
run as Preview. The aggregate rehearsal proof covers the GA set (`GA_CELLS` in
`e2e/runner/update_rollback.py`); promotion consumes no update/rollback receipt. This section is the operator reading of that driver. It does
not add a gate. The Compose gate in section 6 stays the required runtime proof (founder decision
D9). A deployment running nginx does not prove a Honua server rollback.
Use receipts from the actual server image and required deployment topology.

`preflight` refuses a schema mismatch before any provider mutation. `aws-update-rollback.yml` runs
rehearsals only. A rehearsal must not claim lock qualification: both lock digests are absent.

The customer deploy API is `DeployApi` in `e2e/runner/update_rollback.py`. Prefix
`/api/v1/admin/deploy`.

1. `POST /plan` with `targetId`, `currentRevision` and `desiredRevision`. The plan must report
   `backendRegistered`, the expected backend and target, no `blockingReasons`,
   `capabilities.supportsRollback`, and `readyToSubmit` or `requiresApproval`.
2. `POST /operations` with `submitImmediately: false`, an idempotency key, and reason
   `reviewed candidate-bound AWS update/rollback qualification`. Expect `201` and an `operationId`.
3. A separate caller `POST /operations/{id}/submit` with reason
   `operator approved qualification switch`.
4. Poll `GET /operations/{id}`. Stop on `Failed`, `ManualInterventionRequired` or `Cancelled`.
   The forward switch is accepted when status is `Succeeded`, `Observing` or `Protected`, or when
   `protection.phase` is `observing` or `protected`, and `observedState` equals the desired revision.
5. Roll back with `POST /operations/{id}/rollback` and reason
   `operator approved return to retained baseline`, then poll until status is `RolledBack` and
   `observedState` equals the retained revision.

Actuators in `ACTUATORS`:

| Cell | Actuator | What the driver checks |
|---|---|---|
| `aws-ecs/postgresql` | `terraform-exact-apply` | Uses deploy target backend `honua-aws-ecs-alb`. The ALB listener rule has exactly one target group with weight greater than 0. That ARN is `aws.alb.canary_target_group_arn` in the candidate phase and `aws.alb.stable_target_group_arn` after rollback. Staging copies the running task definition, sets the essential container image to the candidate digest, and sets the `ControlPlane__PlatformRelease__*` environment entries to that image. |
| `aws-serverless/postgresql` | `honua-gitops-aws-lambda` | Preview. Alias name `live` has no `AdditionalVersionWeights`. `ResolvedImageUri` ends with the selected Lambda image digest. Staging pins the alias to the previous version and requires `deregister_on_new_revision=false`. |

In-flight geoprocessing, from the same driver: submit a centroid job and require it still `Running`
across the switch, then finished exactly once (`attemptCount` 1, and started count equals completed
count equals 1).

`tools/ecs_honua_recovery.py` is proposal-only. It does not mutate AWS, approve, or retry. Its
scope document is `honua.ecs-recovery-scope/v1`, on an isolated `honua-qual-*` substrate. The
trusted signers it accepts are `promote.yml`, `nightly-certification.yml` and `release-train.yml`.

`mcp/release_rollback.py` is a command-line program. This repo ships no MCP server for 2026.1.
One invocation creates one durable parent operation from exact lock B to retained lock A:

```bash
python mcp/release_rollback.py \
  --environment environment.json \
  --from-lock retained/lock-b.json \
  --to-lock retained/lock-a.json \
  --store operations \
  --receipt rollback-receipt.json
```

Reissuing that call resumes the same operation. A divergent plane ends
`ManualInterventionRequired`. The provider command comes from `environment.json`.

An actuator description is not execution evidence. Retain authenticated producer receipts for
any claimed ECS or Lambda run; this page makes no installed qualification claim.

## Where the evidence is

The required runtime evidence is the GA Docker Compose cell `upgrade-compose-normal` and, on the
schedule, `upgrade-compose-negative-control` (section 6). Every `upgrade-kind-*` fragment is
advisory Preview admission evidence under D9 and leaves `overallStatus` unchanged.

Look for `kind-upgrade-admission.json` in `upgrade-kind-evidence-<scenario>-<pair>`. It records
the selected `priorSource`, the identity source, and the artifact identities that discovery could
verify or resolve. A published pair needs signed release artifacts for both sides, including
immutable server image and chart bindings. Unsigned and trunk-pin discovery are diagnostic.
Every current receipt has `status: blocked`, `runtimeExecuted: false`, and
`certifiedReleasePair: false`, with a reason in `why`. The cells run artifact discovery and
admission only. A published pair still needs separate proof of a retained managed PostgreSQL
backup restore with the exact baseline and candidate artifacts before runtime qualification.
