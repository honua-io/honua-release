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

No single install has time for every fault. The seed therefore deals the whole catalogue into parts. One run of the
workflow runs them all, `soak_parallel` of them side by side, each on an install of its own that it deletes itself. Each
part ends with at least one overlap.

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
`not_overlapping`, which is no failure and proves nothing. The summary says when each was seen: a failover that heals in the moment
of the second injection could still count, and the two times show it.

An alarm that says nobody is served is explained by a lost task only on the standard variant, which has just one.

The sweep at the end fails the soak when an acknowledged write is missing, stored twice or holds a value the server did
not acknowledge, when an import did not complete or lacks a row, or when an alarm is still on.

## The verdict

| Verdict | Exit code | Meaning |
| --- | --- | --- |
| `fail` | 1 | an injection failed, was not reached, proved nothing or met a refusal of AWS, or the sweep found lost work |
| `incomplete` | 2 | nothing failed, but not every fault of the variant or fewer than three overlaps were proven |
| `pass` | 0 | every fault of the variant and at least three overlaps were proven, and nothing failed |

A part alone is therefore at best `incomplete`; its job is green when nothing failed. The last job of the run,
`soak-verdict`, judges all parts together.

**What a verdict is about.** One server image, by its digest and by the commit of the server it was built from, which the
registry states. The verdict reads from GitHub every attempt of every part that ever soaked an image of that commit, in
any run and at any commit of this repository. Building the same commit again therefore inherits its red attempts. The
parts of one run prove the image they ran on; a red attempt of any run counts against it. Each part's job has the digest
and the source commit in its name, so nobody chooses what counts.

The source commit is read from the registry without signing in. An image in a registry that needs a sign-in stops the soak
before it creates anything.

The verdict is a `fail` when any attempt:

- has not finished, left no summary, or failed a step other than its verdict;
- found a problem of its own, or did not verify its acknowledged writes;
- left an install that was not proven to be deleted.

It is a `fail` as well when a run or a job is missing on GitHub, which shows as a gap in the run numbers or in GitHub's
own count, or when a part of the run ran again although an attempt of it was good.

A run or a part that, by GitHub's record of its steps, never began to create its install tested nothing. It does not
count, but the verdict lists each one with its reason and who started it.

**The only excuse.** A red attempt is excused only when AWS refused a call that the suite made itself, while nothing was
under test: as it created the install, or before a fault had started. The verdict accepts it when all of these hold:

- the attempt's record names the call, its code and its time, and its `rigReasons` explain word for word all that went
  wrong; a finding about the server at any time keeps the attempt red;
- its install was proven to be deleted;
- the proving run has a good attempt of the same part with the same seed, minutes, variant, catalogue and suite commit;
- no other attempt of that part is excused, in all runs together.

A refused call of anyone else excuses nothing: neither one of the server nor one of the installer's update script, nor one
by a resource or endpoint policy, which the install brings itself.

**After its fault has started, nothing excuses a case.** Whatever breaks it off, it keeps every measurement made so far,
judges the inbox entries it has seen, makes each check that can still be made, and counts as not recovered if no recovery
was measured. Times count from the fault. A start that AWS refused put nothing under test.

**Everything else stays with the server commit**: lost work, an unhealed fault, a late recovery, an alarm, an inbox entry
or a wording the catalogue does not expect, load that stood still, time that ran out, an install that could not be
created, signed in to or deleted. It is the same when the suite itself was wrong: if it changed something on AWS before
the recovery, nobody knows whether the server would have healed. Only a new commit of the server starts clean.

**The history stays visible.** The verdict of a later server lists every red attempt of the earlier ones with what it
found. `soak_explanations`, `ATTEMPT=TEXT`, adds the cause someone found; without it the verdict says that none was given.
Neither changes a result.

### Repeat a part after a refused call

1. **Fix the permission before you re-run.** A second refusal uses up the one excuse of that part.
2. Use "Re-run failed jobs" on the same run. It keeps the suite commit and the inputs. "Re-run all jobs" repeats good
   parts as well, which fails the verdict. A new run starts from the newest trunk, so it is no repeat once trunk has moved.
3. Do it within 30 days of the run. GitHub allows no re-run after that.
4. Ask for a verdict that knows the excuse, as below. The run's own verdict still fails, because a run keeps its inputs.

A fix that needs a change in this repository cannot be repeated this way, because the re-run does not contain it. Then,
and after a refusal during a fault, the server commit stays red. Any new server commit starts clean, also an empty one;
its verdict lists the red attempts of the earlier commits. So find missing permissions with a short run before a long soak.

An attempt is named as in the name of its report, `<run id><two digits of the part>-<attempt>`:

```bash
gh workflow run live-failure-suite.yml --ref trunk -f case_set=soak-verdict -f server_image=<repository>@sha256:<digest> \
  -f soak_run=<run id> -f soak_rig_faults="<attempt>=<evidence>"
```

The verdict shows each excuse, who gave it, what the attempt found, its run and the run that is to prove the image. Only this workflow on trunk gives a verdict. `command.py combine` prints
the same anywhere else, but as `not_a_verdict`.

Whoever relies on the verdict for a certain fault names it in `soak_claims`; the verdict is then a `fail` when no part
proved that fault. **Hard worker death is not covered**: ECS asks every worker to stop before it kills it, so no soak
shows yet that a job finishes when its worker dies without warning. Every verdict says so in its `notices`.

A verdict is as old as its oldest good part: `observedAt` is the time that part ended, and not the time of the verdict.
Each case has its own `observedAt`. A verdict with a part that has no time is `incomplete`.

`summary.json` has one verdict for each injection, with the requests that failed and what the inbox said, the mean and
worst recovery, `missingProof`, and `notCovered`: the faults no soak can inject yet, each with what it needs. While a
soak runs, `soak-progress.json` holds the same for the injections so far.

## Run one

Dispatch `live-failure-suite.yml` with `case_set: soak`, a `server_image`, a `bad_image_uri` and, to repeat a soak, its
`soak_seed`. A plan can be read without AWS, and says how many parts there are:

```bash
python3 tools/live_failure_suite/soak/command.py plan --stack-name honua-gate-1 --stack-variant high-availability \
  --seed 7 --part 1 --minutes 170 --bad-image-uri <repository>@sha256:<digest> --out /tmp/soak
```

**Try a run without AWS first.** With `soak_dry_run: true` the same workflow draws the matrix, plans every part, uploads
the reports and asks for the verdict, but each part stops before it assumes a role. The run always ends red: its verdict
is a `fail`, and no verdict counts a part that did not begin its install. What counts is the step "Check that the dry run went as a
soak would, up to AWS". It says nothing about the roles, the reservation of the account or the server.

The same seed, minutes and variant draw the same faults only from the same catalogue, which `catalogue` identifies.

## One soak at a time

A soak has the account for itself, because its installs share the account's threat detector, configuration recorder and
limits. `tools/gate_reservation.py` keeps the two sides apart:

- Before each of its installs the soak refuses if a run of another installing workflow is under way, if a gate stack
  that is not one of its own parts is live, if one of its own parts ended without being deleted, or if the detector or
  the recorder does not exist yet. The first install would otherwise own it, and take it away from the others when it
  is deleted.
- Before its first role, every other workflow that installs refuses while a soak is under way.
- Runs of this workflow wait for each other.
- A run of the suite with groups of cases (`cases: "a,b;c"`, one install for each group) follows the same rules.
  Every group is checked before the first install: a case that does not exist, does not fit the variant or lacks its
  image ends the run.

GitHub shows a run from its dispatch on, so when both start at once at least one of them sees the other.
An install that someone starts by hand, outside GitHub, does not ask and is not stopped. The check before each part is
the guard against it: the next part finds the live stack and refuses.

At most four installs fit side by side: a region allows five trails, one is standing, and each install creates one. The
account's ten NAT gateways in a zone are enough for that, because an install uses at most one in each of its zones.

An install that was not deleted still uses those limits. When the job of a part or group is over and its stack is still
there, or its teardown failed, no other install of the run starts: each remaining one is red and says what is left. The
hourly reaper deletes a stack once it is six hours old. After a failed teardown, use "Re-run failed jobs" once
nothing is left. Re-running only another part refuses, because GitHub still shows the failed teardown of the job that
did not run again.

Installs side by side register their sign-in callbacks one after the other. `sign-in-callback.json` in each report, and
`signInCallback` in its summary, say how many tries that took, how long, and why AWS refused the earlier ones.

## Why it cannot reach another install

The run reads the stack from AWS and refuses to start unless all of these hold:

- the stack's name is `honua-gate-` and a number;
- the stack carries every tag that marks a disposable chaos target, and the `HonuaGateAttempt` tag of this very run;
- the install's template has the `QualificationFault` parameter, which only the qualification package adds.

The name and the chaos tags are checked again before every injection. The role that injects faults can be assumed only by this workflow on trunk, and may change only such stacks.
