# Release promise

`release-promise.v2.json` is the release contract. `tools/rc_gate_window.py` evaluates it for rc
admission from row receipts only: a workflow's colour never satisfies a row.

## Candidate identity

A candidate is one frozen `platform-lock.json`. The sha256 of its bytes is the candidate ID. The lock
pins five identities, and every receipt reports what it observed for the ones its row names
(`observes` in the contract):

| Identity | Read from the lock |
|---|---|
| `serverDigest` | `components.honua-server` image artifact `digest` |
| `installerSha` | `installer.revision` |
| `templateSha256` | `installer.package.templateSha256` |
| `consoleBundleSha256` | `components.honua-console` static-bundle artifact `sha256` |
| `studioTag` | `components.honua-console.studio.tag` |
| `sdkVersions` | coordinate to version of every SDK component artifact |

A lock that binds no value for an identity (absent, or the literal `pending`) fails every row that
observes it. The installer package stays `pending` in `platform-manifest.yaml` until the candidate
freeze publishes the package; a pending package therefore fails all fresh-install rows.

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
defaults (Small, ARM64, Cognito); other sizes and identity options are not qualified for rc.3.
`runs-itself` covers eight fault rows. Exploratory findings block only at P0 and P1; P2 findings ship
as known gaps in the notes.

A row whose producer `state` is `planned` stays in the contract and fails closed until its producer
is built. `tools/validate_platform.py` fails the required `validate` check when a `built` row names a
workflow that does not exist, or one with no successful trunk run in the last 30 days.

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
    "consoleBundleSha256": "sha256:<64 hexadecimal characters>",
    "studioTag": "v0.5.9"
  }
}
```

A row passes only when:

- the newest completed trunk run, in the producer's own repository, of each producer workflow that
  names the candidate (by receipt or run name) concluded success inside the window. A later run that
  names no candidate and was dispatched but did not succeed (a retry that failed before writing its
  receipt) also supersedes it, so an older pass never outranks a newer failure. Routine scheduled runs
  do not;
- its receipt names this candidate ID, records `executed: true`, a check total above zero and zero
  failed checks, and `status: "pass"`;
- `observedAt` falls inside that run;
- every observed identity equals the lock, and every identity the row observes is present.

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
the admitted lock.

## Producer notes: agent-default-deny

`gate-agent-safety.yml` (`tools/agent_safety_gate.py`) implements `security-agent-default-deny`
without an installed stack. It boots the exact candidate image@digest with the e2e compose harness
and mints an agent-kind API key. As that agent it submits every operation that the candidate's
catalog marks other than read-only, and each one must come back as a proposal awaiting approval.
It then calls every mutating route in the candidate's admin OpenAPI document, on the candidate's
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

`release-promise.v1.json` is kept as history. rc admission no longer evaluates it; the
`tools/release_promise.py` path that still reads it is to be removed.
