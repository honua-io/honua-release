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

Do not re-run a driver run, whole or in part. A second attempt is always red; dispatch a new run.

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
the canonical parameter packages through `tools/parameter_packages.py` against the verified qualification template,
covering both branches of every parameter-driven condition including a default Cognito sign-in install without external
OIDC overrides. The customer package is checked by digest only, as the release promise says.

`proven` is not permission to publish. The release promise also asks for the exploratory session and the count of open
high security findings, which are not gates here.

## Add a gate's missing part

[`certification/release-gates.v1.json`](../certification/release-gates.v1.json) lists every case of every gate and who
produces it. A `planned` producer says what is missing and is never counted, whatever evidence it leaves. To build one:

1. Add a job to `release-gates.yml` with the producer's name and add it to the verdict job's `needs`. A producer that
   uses live AWS runs only `if: inputs.live_aws`, in the `gate` environment.
2. Have it upload `case-results.json`, and download that file to `evidence/<producer>/` in the verdict job:

   ```json
   {
     "schema": "honua.gate-case-results/v1",
     "producer": "live-failure-suite",
     "candidateLockSha256": "sha256:<the lock job's candidate_lock_sha256>",
     "cases": [{"id": "ecs_task_kill", "status": "passed", "detail": "", "evidence": "https://github.com/honua-io/<repository>/actions/runs/<id>"}]
   }
   ```

   Report exactly the planned cases, each with the link of the workflow run that measured it. A producer that only
   reads earlier runs may report `not-run`, which is not proven; from a live producer it is red. `passed` is the only
   passing status: a live failure case that ends in `expected_fail` has not kept the promise. The verdict does not open
   the link, so the producer answers for it. It must also check that the installed stack runs the locked server image
   and template before it names the lock.
3. Set the producer's state to `built`, remove `missing`, and write a new lock. Dropping or moving a case also
   means editing the case list in `tools/test_release_gates.py`, so nobody weakens a gate in passing.

Each gate result and each case has a `receipt` field. It is null until gates sign receipts.

## Who can use the cloud role

A pull request cannot start the driver: `workflow_dispatch` is its only trigger. Only the `candidate-round` and
`parameter-packages` jobs may ask for an identity token, and only with `live_aws`. Every job that assumes a role runs
in the `gate` environment, which GitHub allows only for trunk. A branch that edits these files cannot enter that
environment, so it cannot obtain the environment's identity.
