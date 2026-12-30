# Live failure soak

The live failure suite proves that the product recovers from each fault once, in a fixed order. The soak breaks one
disposable install again and again, in an order nobody chose, while people keep using it.

## What a soak does

1. The `live-failure-suite` workflow creates an install from the qualification template, as for the suite.
2. A seed draws every fault, pause and overlap before the first injection. The plan is kept as `soak-plan.json`.
3. One request a second reads, adds and edits features until the end. Beside it, an import of 50,000 rows starts every
   two minutes; its rows are published, read back and compared with those that were sent.
4. Faults come one at a time. In the last third a running task is also stopped before the first fault has healed.
5. At the end every acknowledged write and every import the server confirmed is accounted for, and the install is
   deleted. An import whose confirmation was lost is only listed, in `importsWithoutAnswer`.

No single run has time for every fault. The seed therefore deals the whole catalogue into parts, each of which runs on
an install of its own and ends with at least one overlap.

## What each injection must show

| Assertion | Fails when |
| --- | --- |
| Healed in time | recovery takes longer than the fault's limit, or the run itself had to help |
| Told in plain words | a fault the product may not fix alone brings no new ops inbox entry that names its cause, or one that offers another cause as well |
| No false alarm | the inbox shows an entry, or an alarm by its own id, that the fault does not explain |
| Work finishes | an interrupted import ends in anything but `Completed`; a clean failure is not a pass |
| Back to normal | after 15 minutes there are not yet two minutes in which no request failed, no alarm was on that was off before the soak, and enough reads, adds, edits and an import succeeded |
| The load was there | for more than a minute no request of the load ended, neither well nor badly |

An overlap counts only if the first fault was still felt right before and right after the second was injected: a write
failed because the database was failing over, or the failed release had not been rolled back. Otherwise the outcome is
`not_overlapping`, which is no failure and proves nothing. The summary says when each was seen.

An alarm that says nobody is served is explained by a lost task only on the standard variant, which has just one.

The sweep at the end fails the soak when an acknowledged write is missing, stored twice or holds a value the server did
not acknowledge, when an import did not complete or lacks a row, or when an alarm is still on.

## The verdict

| Verdict | Exit code | Meaning |
| --- | --- | --- |
| `fail` | 1 | an injection failed, was not reached, proved nothing or met a refusal of AWS, or the sweep found lost work |
| `incomplete` | 2 | nothing failed, but not every fault of the variant or fewer than three overlaps were proven |
| `pass` | 0 | every fault of the variant and at least three overlaps were proven, and nothing failed |

One part is therefore at best `incomplete`, and its job is red. The parts of a soak pass together. All of them are
dispatched with one `soak_campaign` name, and the verdict reads every run of that name from GitHub:

```bash
python3 tools/live_failure_suite/soak/command.py combine --campaign <name>
```

Nobody chooses which runs count. Each attempt is listed with its run, stack, times, deletion, overlaps and problems, and
other campaigns on the same commits are named. The verdict is `fail` when any attempt:

- has not finished, left no summary, or failed a step other than its verdict;
- found a problem of its own, or did not verify its acknowledged writes;
- left an install that was not proven to be deleted.

A part may have one red attempt, and only when AWS or the rig caused it. Name it with its evidence:
`--rig-fault <run id>-<attempt>="<evidence>"`. The verdict shows both attempts. An attempt that lost work, met a fault
that did not heal, or left its install behind cannot be excused. A part that was good may not run again.

Whoever relies on the verdict for a certain fault names it with `--claim`; the verdict is then a `fail` when no part
proved that fault. **Hard worker death is not covered**: ECS asks every worker to stop before it kills it, so no soak
shows yet that a job finishes when its worker dies without warning. Every verdict says so in its `notices`.

Parts are added up only when seed, minutes, variant, catalogue, commit and server image are the same.

`summary.json` has one verdict for each injection, with the requests that failed and what the inbox said, the mean and
worst recovery, `missingProof`, and `notCovered`: the faults no soak can inject yet, each with what it needs. While a
soak runs, `soak-progress.json` holds the same for the injections so far.

## Run one

Dispatch `live-failure-suite.yml` with `case_set: soak`, a `server_image`, a `bad_image_uri`, a `soak_campaign`, a
`soak_seed` and a `soak_part`. A plan can be read without AWS, and says how many parts there are:

```bash
python3 tools/live_failure_suite/soak/command.py plan --stack-name honua-gate-1 --stack-variant high-availability \
  --campaign example --seed 7 --part 1 --minutes 170 \
  --bad-image-uri <repository>@sha256:<digest> --out /tmp/soak
```

To repeat a soak, use the seed, part, minutes and variant of its `soak-plan.json` at the `commit` it names. Another
catalogue of faults, which `catalogue` identifies, draws other faults from the same seed.

## Why it cannot reach another install

The run reads the stack from AWS and refuses to start unless all of these hold:

- the stack's name is `honua-gate-` and a number;
- the stack carries every tag that marks a disposable chaos target, and the `HonuaGateAttempt` tag of this very run;
- the install's template has the `QualificationFault` parameter, which only the qualification package adds.

The name and the chaos tags are checked again before every injection. The role that injects faults can be assumed only by this workflow on trunk, and may change only such stacks.
