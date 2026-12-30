# Live failure soak

The live failure suite proves that the product recovers from each fault once, in a fixed order. The soak breaks one
disposable install again and again, in an order nobody chose, while people keep using it.

## What a soak does

1. The `live-failure-suite` workflow creates an install from the qualification template, as for the suite.
2. A seed draws every fault, pause and overlap before the first injection. The plan is kept as `soak-plan.json`.
3. One request a second reads, adds and edits features, and a small import runs every two minutes, until the end.
4. Faults come one at a time. In the last third a running task is also stopped before the first fault has healed.
5. At the end every acknowledged write and every accepted import is accounted for, and the install is deleted.

## What each injection must show

| Assertion | Fails when |
| --- | --- |
| Healed in time | recovery takes longer than the fault's limit, or the run itself had to help |
| Told in plain words | a fault the product may not fix alone brings no ops inbox entry that explains the cause |
| No false alarm | the inbox shows an entry the fault does not explain |
| Work finishes | an interrupted import ends in anything but `Completed`; a clean failure is not a pass |
| Back to normal | after 15 minutes a request still fails, or an alarm is on that was off before the soak |

The sweep at the end fails the soak when an acknowledged write is missing, stored twice or holds a value the server did
not acknowledge, when an accepted import did not complete, or when an alarm is still on.

A soak passes only if every planned injection healed or was escalated as expected. One that was not reached, proved
nothing or met a refusal of AWS turns it red. `summary.json` has one verdict for each injection, the mean and worst
recovery, and `notCovered`: the faults no soak can inject yet, each with what it needs.

## Run one

Dispatch `live-failure-suite.yml` with `case_set: soak`, a `server_image`, a `bad_image_uri` and `soak_minutes`. To
repeat a soak, pass its `soak_seed` with the same minutes and variant. A plan can be read without AWS:

```bash
python3 tools/live_failure_suite/soak/command.py plan --stack-name honua-gate-1 --stack-variant high-availability \
  --seed 7 --minutes 170 --bad-image-uri <repository>@sha256:<digest> --out /tmp/soak
```

## Why it cannot reach another install

The run reads the stack from AWS and refuses to start unless all of these hold:

- the stack's name is `honua-gate-` and a number;
- the stack carries every tag that marks a disposable chaos target, and the `HonuaGateAttempt` tag of this very run;
- the install's template has the `QualificationFault` parameter, which only the qualification package adds.

The name and the chaos tags are checked again before every injection. The role that injects faults can be assumed only by this workflow on trunk, and may change only such stacks.
