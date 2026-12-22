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
the digest of the gate plan. It also holds the platform lock's digest, which existing receipts call the candidate ID.

Anyone can check a lock. The check derives it again from the trunk commit it names and refuses any difference:

```bash
python3 tools/candidate_lock_file.py verify --lock candidate-lock.json
```

A changed pin or a changed gate plan needs a new lock.

## Run the driver

```bash
gh workflow run release-gates.yml --ref trunk -F candidate_lock=@candidate-lock.json
```

This installs nothing in AWS, and its verdict can never be proven. Add `-f live_aws=true` to install and break stacks
in the test account. That takes hours, costs money and needs the release owner's go-ahead.

With `live_aws` the driver runs `candidate-round.yml`, which checks the lock against the manifest on trunk. Trunk must
therefore still carry the candidate's manifest and matrix.

The driver does not start the tests of the candidate image. Their producers must already have run for this candidate:
see `tools/promise_dispatch.py` and [the release promise guide](../certification/RELEASE-PROMISE.md).

Do not re-run a driver run, whole or in part. A second attempt is always red; dispatch a new run.

## Read the verdict

The run summary shows the verdict and every case that is not proven. `release-gates-verdict.json` in the run's
artifacts holds the same result with the evidence links.

| Verdict | Meaning | Run |
|---|---|---|
| `proven` | Every planned case of all six gates passed for this candidate | green |
| `red` | At least one case failed, or should have run and left no proof | red |
| `not-proven` | Nothing failed, but some case has no producer yet or needed live AWS that was not requested | red |

A case is red when its job failed, was skipped, was cancelled or timed out, when its evidence is missing, unreadable
or names another candidate, and when it reports anything but a pass. "Blocked", "waived" and "expected failure" are
not passes.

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
     "cases": [{"id": "ecs_task_kill", "status": "passed", "detail": "", "evidence": "https://..."}]
   }
   ```

   Report exactly the planned cases. `passed` is the only passing status: a live failure case that ends in
   `expected_fail` has not kept the promise. The producer must check that the installed stack runs the locked server
   image and template before it names the lock.
3. Set the producer's state to `built`, remove `missing`, and write a new lock.

Each gate result and each case has a `receipt` field. It is null until gates sign receipts.

## Who can use the cloud role

A pull request cannot start the driver: `workflow_dispatch` is its only trigger. Only the `candidate-round` job may ask
for an identity token, and only with `live_aws`. Every job of the round that assumes a role runs in the `gate`
environment, which GitHub allows only for trunk. A branch that edits these files cannot enter that environment, so it
cannot obtain the environment's identity.
