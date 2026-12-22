# AI journey evaluation

One harness for the agent-facing parts of the Honua journey: choosing install parameters, operating Honua through
MCP, and developing with the SDK. It runs real tasks through the Claude Code and Codex CLIs, with and without the
part's skill, and a rule in code decides whether the skill earns its place.

```bash
PYTHONPATH=tools python3 -m ai_journey_eval run \
  --template "$INSTALLER_TEMPLATE" --skill "$SKILL_DIRECTORY" --output artifacts/install-parameters
PYTHONPATH=tools python3 -m ai_journey_eval report artifacts/install-parameters
```

Both CLIs must be signed in with a subscription; API keys are refused. The host must allow unprivileged user
namespaces. The installer template and the skill are inputs, so neither has to live here. Results stay under `artifacts/`, which is never committed.

Three runs per task is the default, which gives the shipped 25-task set the 75 runs per arm the rule needs.
`--first-run 4 --runs 2` extends a three-run campaign; report both directories.

After fixing a scorer or an expectation, `rescore` applies it to the recorded answers without new runs. It refuses a
task whose opening changed, and marks a trial `needs-new-run` when the agent would have been told something else.

To re-test a changed skill without repeating the baseline, run `--arms with-skill`, then `report` with the baseline
directory and the new one. Both must use the same task set and template. A directory that holds both arms cannot be
combined with a second with-skill run, so keep the baseline in its own directory.

## A trial

1. A private directory receives the task's input files, a copy of the subscription login and, in the with-skill arm
   only, the skill.
2. The CLI starts in its own user, mount and process namespace. `/home`, `/root`, `/mnt`, `/opt`, `/run` and the
   temporary directories are empty there, so personal instructions, skills, settings and checkouts do not exist. The rest
   of the host is read-only.
3. A probe inside that namespace must find none of the hidden host paths and no `CLAUDE.md` or `AGENTS.md`. The CLI's
   own list of loaded skills must then, on every turn, contain the skill in one arm and not in the other, no host skill, and no MCP
   server. A trial that fails either check is `crashed`.
4. The agent gets the opening message and the answer format. A scorer checks the answer without a model. If it is
   wrong, the simulated customer states each visible problem in one sentence, at most twice.

`success` means the first answer was right. `sentencesToDone` counts the customer's sentences up to the right answer,
or is null when it never came. The answer format is not counted.

## Pass rule

`pass_rule.py` decides from the trial records. Exit status is 0 for `pass` only.

- `invalid`: nothing ran, executed trials differ from planned ones, a trial crashed, or the arms are not paired.
- `insufficient-sample`: fewer than 75 runs per arm and model, 10 tasks, or 3 runs of any task. The report shows the
  rates and intervals but declares neither a pass nor a gain.
- `fail` or `pass`: each model must meet all of these on its own:
  - success with the skill is at least 0.90, and not lower than without it;
  - every task succeeds in at least two thirds of its with-skill runs, so one broken task cannot hide in the average;
  - a gain that is both large and significant: at least 15 points more success where the baseline is under 0.90, or a
    median `sentencesToDone` at least 20% lower.

A few runs of one task cannot show significance, so the test pools across tasks: a one-sided exact rank-sum permutation
test that relabels runs only within their own task. Each of the two routes to a gain is tested at 0.025, which keeps
the overall error rate at 5%. With 75 runs per arm the test sees success rise from 0.80 to 0.95 about three times in
four. The observed gain must also reach 15 points, so a skill whose true gain is exactly 15 points passes about half
the time; larger gains pass more often, and more runs do not lower the 15-point bar. The result holds for the task set
that ran, not for tasks it leaves out. Fix the number of runs before looking at results.

The median of an even number of runs is the lower of the middle two. Success rates carry Wilson 95% intervals, their difference a Newcombe interval, and medians an order-statistic
interval. These treat runs as independent.

## Add a part

Write a task set (`tasks/*.yaml`: `id`, `opening`, `expected`) and a class that implements `JourneyPart`: the answer
format, the workspace files, validation of expectations, and a scorer that returns one `Check` per fact. Score observed
results, never the agent's claim. `install_parameters.py` is the example.

Expected install parameters follow the installer's template and its install guide. Where only the guide states a
requirement, the task tests whether the skill carries it; an agent without the skill cannot be expected to know it.
