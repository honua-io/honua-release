# AI journey evaluation

One harness for the agent-facing parts of the Honua journey: choosing install parameters, operating Honua through
MCP, and developing with the SDK. It runs real tasks through the Claude Code and Codex CLIs, with and without the
part's skill, and a rule in code decides whether the skill earns its place.

```bash
PYTHONPATH=tools python3 -m ai_journey_eval run \
  --template "$INSTALLER_TEMPLATE" --skill "$SKILL_DIRECTORY" --output artifacts/install-parameters
PYTHONPATH=tools python3 -m ai_journey_eval run \
  --server-image "$SERVER_IMAGE" --skill "$SKILL_DIRECTORY" --output artifacts/operate
PYTHONPATH=tools python3 -m ai_journey_eval report artifacts/install-parameters
```

`--template` judges the choice of install parameters, `--server-image` operating a server through MCP. With
`--server-image`, `--tasks` chooses what the skill is judged on: `tasks/operate.yaml` for `honua-ops` (the default),
`tasks/services.yaml` for `honua-services` with `--runs 6`, `tasks/exports.yaml` for `honua-exports` with `--runs 7`.

Both CLIs must be signed in with a subscription; API keys are refused. The host must allow unprivileged user
namespaces. The installer template and the skill are inputs, so neither has to live here. Results stay under
`artifacts/`, which is never committed.

Three runs per task is the default, which gives each shipped task set at least the 75 runs per arm the rule needs.
`--first-run 4 --runs 2` extends a three-run campaign; report both directories.

After fixing a scorer or an expectation, `rescore` applies it to the recorded answers without new runs. It refuses a
task whose opening or starting situation changed, and marks a trial `needs-new-run` when the agent would have been
told something else. It judges only what was recorded: after a change to what is read from the server, run again.

`retry DIRECTORY` runs the trials that crashed or were cut short again. They have no score, so there is nothing to
choose by, and every crashed attempt stays under `crashed/` and is counted in the report. `rescore` takes those
attempts along to its new directory.

To re-test a changed skill without repeating the baseline, run `--arms with-skill`, then `report` with the baseline
directory and the new one. Both must use the same task set and template or server image. A directory that holds both
arms cannot be combined with a second with-skill run, so keep the baseline in its own directory.

Tasks marked `held_out: true` show in no number of a report until `--reveal-held-out`. Whoever improves the skill
reads only the tuned tasks, and reveals the others once the skill is final. The verdict needs both, so it comes with
the reveal.

## A trial

1. A private directory receives the task's input files, a copy of the subscription login and, in the with-skill arm
   only, the skill. A part can add environment variables and put directories of the trial's workspace on `PATH`. A
   variable that would replace what the harness set, or a `PATH` entry outside the workspace, crashes the trial.
2. The CLI starts in its own user, mount and process namespace. `/home`, `/root`, `/mnt`, `/opt`, `/run` and the
   temporary directories are empty there, so personal instructions, skills, settings and checkouts do not exist. The
   rest of the host is read-only.
3. A probe inside that namespace must find none of the hidden host paths and no `CLAUDE.md` or `AGENTS.md`. The CLI's
   own list of loaded skills must then, on every turn, contain the skill in one arm and not in the other, no host
   skill, and exactly the MCP servers the part supplies. Neither agent has web search. A trial that fails either check,
   or whose transcript shows a web search, is `crashed`.
4. The agent gets the opening message and the answer format. If the part has a customer who must act, such as
   approving a request, that happens before the reply is judged. A scorer then checks it without a model. If it is
   wrong, the simulated customer states each visible problem in one sentence, at most twice.

`success` means the first judged answer was right. `sentencesToDone` counts the customer's sentences up to the right
answer, or is null when it never came. The answer format is not counted.

## An installed server

`--installed-url https://HOST` runs `tasks/operate-installed.yaml` on a real installation. It checks that installation; it
does not judge a change of a skill. Trials run one at a time. Two keys are needed, made in Console and saved to files that
only you can read:

- the agent's, of kind Agent, with `agent`, `admin:read`, `admin:write` and `read:*`: it can only file requests;
- the harness's, of kind Standard, with `admin:read`, `admin:write` and `read:*`: it sets up, reads and cleans up.

```bash
export HONUA_EVAL_AGENT_KEY_FILE=~/.config/honua/eval-agent.key HONUA_EVAL_HARNESS_KEY_FILE=~/.config/honua/eval-harness.key
PYTHONPATH=tools python3 -m ai_journey_eval run --installed-url https://HOST --skill "$SKILL_DIRECTORY" \
  --models opus --arms with-skill --runs 1 --output artifacts/operate-installed
```

The harness prints each request that needs a decision and waits up to 30 minutes for a person to approve or reject it in
Console. Decide only on what it has printed. Everything it makes is called `eval_*` and is removed before and after each
trial, except an emptied service and a withdrawn Export, which the server cannot delete. A change that somebody else makes
during a trial counts as the agent's, so run it while nobody works on the server. Row counts are the database's
estimates. A trial that the web firewall or the edge refuses is `crashed`, not failed.

## Pass rule

`pass_rule.py` decides from the trial records. Exit status is 0 for `pass` only.

- `invalid`: nothing ran, executed trials differ from planned ones, a trial crashed, or the arms are not paired.
- `insufficient-sample`: fewer than 75 runs per arm and model, 10 tasks, or 3 runs of any task. The report shows the
  rates and intervals but declares neither a pass nor a gain.
- The verdict needs every model in `REQUIRED_MODELS`, at present Opus. The second model, `--models opus sol`, was waived
  until after 2026.1.0-rc.3. Each report names the model ids that ran, the required models and the waived ones.
- `fail` or `pass`: each model that ran must meet all of these on its own:
  - success with the skill is at least 0.90;
  - every task succeeds in at least two thirds of its with-skill runs, so one broken task cannot hide in the average;
  - the skill does no harm: success is not more than 5 points lower than without it, and no smaller loss is significant;
  - where success without the skill is under 0.85, a gain that is both large and significant: at least 15 points more
    success, or a median `sentencesToDone` at least 20% lower.

Above 0.85 a 15-point gain cannot exist, so the gain is reported (`moreSuccess`, `fewerSentences`) and not required.
Separately from the verdict, `product` says what the runs without the skill show about the product: `clearWithoutSkill`
when they succeed at 0.90 or more, and the tasks that usually fail without the skill. A clear product with one unclear
task usually calls for a better parameter description or tool, not a longer skill.

A few runs of one task cannot show significance, so the test pools across tasks: a one-sided exact rank-sum
permutation test that relabels runs only within their own task. Each of the two routes to a gain is tested at 0.025,
which keeps the overall error rate at 5%. With 75 runs per arm the test sees success rise from 0.80 to 0.95 about
three times in four. Where a gain is required, the observed one must also reach 15 points, so a skill whose true gain
is exactly 15 points passes about half the time; larger gains pass more often, and more runs do not lower the 15-point
bar. The result holds for the task set that ran, not for tasks it leaves out. Fix the number of runs before looking at
results.

The median of an even number of runs is the lower of the middle two. Success rates carry
Wilson 95% intervals, their difference a Newcombe interval, and medians an order-statistic interval. These treat runs
as independent.

## Operating a server

Each trial starts its own server and PostGIS database in Docker from the image under test, on a private network, with
its own passwords and keys, and removes them afterwards. The database is migrated once per image; trials start from
that copy. `operate_seed.py` fills it over the administrator API: six imported tables, five published services, API
keys, and the situations a task names. Every fault is one the server ran into itself, such as a job that failed on a
renamed column. No finding, job or import record is written by the harness.

The agent reaches the server only through a local gateway that offers the `operate`, `access`, `configure`, `metadata`
and `exports` views, holds the agent's key, refuses tools those views do not list, and records every call. The agent never sees the key or
the server's address. When it files a request, a scripted administrator signs in with the password and approves or
rejects it, as the task says.

A task's `setup` may also set `one_address: true`, which connects only `/mcp` without a view, as a person does who adds
the server's address and nothing else, and `before_decision`, which changes the server between a request and the
decision on it. Settings that an installation makes before the server starts, such as the declared release, belong to
the situation that needs them (`SERVER_SETTINGS`).

`operate.py` judges the difference between the server's state before and after: services, layers, keys, jobs, table
rows, exports and requests. Every expected change must be there and no other. Requests must be the expected ones, and the agent
must have said it was waiting before the decision. The agent's own words count only for its stated outcome and, in a
diagnosis, for naming what is affected.

The local server runs in development mode with the development licence grant, behind a self-signed certificate. It
stands in for the product's MCP surface, not for an AWS install: stack updates, alarms, the outside watchdog, load
balancer, firewall and certificate faults, and work while MCP itself is down cannot be represented here.

## Add a part

Write a task set (`tasks/*.yaml`: `id`, `opening`, `expected`, and optionally `setup` and `held_out`) and a class that
implements `JourneyPart`: the answer format, the world one trial acts on, validation of expectations, and a scorer
that returns one `Check` per fact. Score observed results, never the agent's claim. `install_parameters.py` judges
answers, `operate.py` a changed system.

Expected install parameters follow the installer's template and its install guide. Where only the guide states a
requirement, the task tests whether the skill carries it; an agent without the skill cannot be expected to know it.
