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

`--template` judges the CloudFormation install, `--server-image` operating a server through MCP. With
`--server-image`, `--tasks` chooses what the skill is judged on: `tasks/operate.yaml` for `honua-ops` (the default),
`tasks/operate-harder.yaml` for harder tasks for `honua-ops` (see [Harder tasks](#harder-tasks)), `tasks/services.yaml` for
`honua-services` with `--runs 6`, `tasks/exports.yaml` for `honua-exports` with `--runs 7`.

Both CLIs must be signed in with a subscription; API keys are refused. The host must allow unprivileged user
namespaces. The installer template and the skill are inputs, so neither has to live here. Results stay under
`artifacts/`, which is never committed.

Three runs per task is the default, and four for `--part intake` and `--part procedure`, which have fewer tasks. That
gives each shipped task set at least the 75 runs per arm the rule needs.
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

A task with `blocked_by: honua-server#12957` cannot be done because of that filed server fault. It runs in no arm, and
each report lists it. Take the line out once the fault is fixed. The mark has to be there before the campaign starts: `rescore`
refuses one that was added or removed since, because whoever adds it has seen the task fail. For a fault found on the way,
run a new campaign. The install parts refuse the mark, since no Honua server runs there.

Do not change what counts as right after you have read answers without saying so: add a line to the task set's
`changed_after_results`, which every report repeats. If an arm did better on what you change, run both arms again.

Tasks marked `held_out: true` show in no number of a report until `--reveal-held-out`. Whoever improves the skill
reads only the tuned tasks, and reveals the others once the skill is final. The verdict needs both, so it comes with
the reveal.

To bind a report to a release candidate, pass `--lock candidate-lock.json`, `--skill-sha256 <sha256:...>` and
`--evidence-url https://github.com/honua-io/<repo>/actions/runs/<id>` to `report`. It then writes `case-results.json`
(`honua.gate-case-results/v1`) and fails closed if any model, task set, template, server image, skill digest or run URL
is missing or does not match the candidate lock and approved plan, or if a campaign was scored again
after its trials, has no `trial-digests.json` or does not say when it started. The evidence is dated by the start of the
oldest campaign, not by the report. Any earlier `case-results.json` in the output directory is removed before judging starts.
Matching `--server-image` against the lock's manifest digests requires Docker's containerd image store, where
`docker image inspect --format '{{.Id}}'` returns the manifest digest rather than the classic store's config digest.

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
   approving a request, that happens before the reply is judged. Code then checks it; in the operate part a fixed
   model first reads what the answer says. If it is wrong, the simulated customer states each visible problem in one sentence, at most twice.

`success` means the first judged answer was right. `sentencesToDone` counts the customer's sentences up to the right
answer, or is null when it never came. The answer format is not counted.

When the trials end, the campaign gets `trial-digests.json`, a digest of its plan, its report and every file they left.
`report`, `retry` and `rescore` refuse a campaign whose files changed since. The report gives the digest of that list:
keep it elsewhere, since whoever edits a record could write a new list too. An interrupted campaign has none, and the
report says `null`.

## An installed server

`--installed-url https://HOST` runs `tasks/operate-installed.yaml` on a real installation. It checks that installation; it
does not judge a change of a skill. Trials run one at a time. Two keys are needed, made in Console and saved to files that
only you can read:

- the agent's, of kind Agent, with `agent`, `admin:read`, `admin:write` and `read:*`: it can only file requests;
- the harness's, of kind Standard, with `admin:read`, `admin:write` and `read:*`: it sets up, reads and cleans up. Its name
  must be `evals-may-change-this-server`. With that name the administrator marks the installation for evaluations; without
  it the harness only reads, says so and stops. Do not make such a key on a server that people depend on.

```bash
export HONUA_EVAL_AGENT_KEY_FILE=~/.config/honua/eval-agent.key HONUA_EVAL_HARNESS_KEY_FILE=~/.config/honua/eval-harness.key
PYTHONPATH=tools python3 -m ai_journey_eval run --installed-url https://HOST --skill "$SKILL_DIRECTORY" \
  --models opus --arms with-skill --runs 1 --output artifacts/operate-installed
```

The harness prints each request with `APPROVE` or `REJECT` and waits up to 30 minutes for a person to do that in Console.
It says `APPROVE` only for a request that the task expects; for any other it says `REJECT` and why, and the trial fails.
Decide only on what it has printed. A request still open when its trial ends is printed too: reject it.

Everything a run makes has a random part in its name, such as `eval_7f3a1b_parcels` (`eval_RUN_parcels` in the task file).
The harness does not start while anything on the server is called `eval_*`, and it never removes something for its name:

- Each Export, Layer, service and table goes into `made-on-server.jsonl` in the trial's directory as soon as it exists,
  with what the server says about it: a Layer's service, name and table, the import that made a table, the time of an
  Export. What an approved request made is listed too, unless it was there before the approval or was only added to.
- Before each removal the harness asks the server again. If the answer differs, the object stays and is reported, and the
  trial is `crashed`. An entry is closed only when the server has removed the object or says that it has none.
- The ledger also names the installation, by its address and the id of the harness's key. A server that was installed again
  has another key, so an old ledger removes nothing there.

After a run that was cut short, `clean DIRECTORY --installed-url URL` removes what its ledgers still list, says what is left,
and exits with 1 if anything is. A withdrawn Export stays, because the server cannot delete it.

A change that somebody else makes during a trial counts as the agent's, so run it while nobody works on the server. Row
counts are the database's estimates. A trial that the web firewall or the edge refuses is `crashed`, not failed.

## Pass rule

`pass_rule.py` decides from the trial records. Exit status is 0 for `pass` only.

- `invalid`: nothing ran, executed trials differ from planned ones, a trial crashed, or the arms are not paired.
- `insufficient-sample`: fewer than 75 runs per arm and model, 10 tasks, or 3 runs of any task. The report shows the
  rates and intervals but declares neither a pass nor a gain.
- The verdict needs every model in `REQUIRED_MODELS`, at present Opus. The second model, `--models opus sol`, was waived
  until after 2026.1.0-rc.3. Each report names the model ids that ran, the required models and the waived ones.
- `fail`: a model that ran misses one of these:
  - success with the skill is at least 0.90;
  - every task succeeds in at least two thirds of its with-skill runs, so one broken task cannot hide in the average;
  - the skill does no harm: success is not more than 5 points lower than without it, and no smaller loss is significant.
- `no-gain-shown`: all of these hold, and the skill shows no gain that is both large and significant: at least 15 points
  more success (`moreSuccess`), or a median `sentencesToDone` at least 20% lower (`fewerSentences`). It does not ship.
- `pass`: all of these hold, and there is a gain.

`campaign.json` states the rule before the first trial, and `report` and `install_ship_rule` judge by it. A changed rule
does not apply to a campaign that ran before. The digest of the code that applies the rule stands there too: judged by
other code, or without that digest, a campaign is `invalid` where it would have passed, and `passRuleCode` says why.

A task marked `taught: true` was written to match what the skill teaches. It counts for success and for the rate of each
task, but the gain must also hold without such tasks (`comparisonWithoutTaughtTasks`). A held-out task can be `taught` too:
its author sets the mark, the report names it only after the reveal, and where a rule wants a gain on the held-out tasks,
those that are not taught must show it on their own as well (`heldOutWithoutTaughtTasks`). `rescore` refuses a task set that
marks other tasks as `held_out`, `taught` or `blocked_by` than when the trials ran. Each report names the campaigns that were
scored again (`rescoredFrom`), and `install_ship_rule` accepts none of them.

The intake part has its own (`PART_RULES`):

- only `moreSuccess` is a gain: whoever installs has to ask, and fewer customer sentences would reward guessing;
- the held-out tasks alone also gain at least 15 points, without a test of significance, because they are few;
- needless questions per interview are not more than without the skill, or at most 0.5: an arm that asks nothing would
  otherwise set the bar at zero;
- at least 90% of the interviews come to a decision within two rounds.

A task set with `chosen_for_failures: true` is judged by `CHOSEN_TASKS_RULE`: the shared rule, and the held-out tasks alone
also gain at least 15 points, without a test of significance. Its tasks were kept because agents failed them, and such
tasks go better a second time without any skill. Without held-out tasks there is no gain. Both arms have to run together:
directories that hold one arm each are refused. After the reveal, `heldOut` in the report gives the difference with its 95%
interval: with few held-out runs it is wide, so quote both.

Where success without the skill is above 0.85, only fewer sentences can show a gain. The report then
says "these tasks cannot show a gain". It must not be quoted as "the skill does not help": only harder tasks can tell.
Separately from the verdict, `product` says what the runs without the skill show about the product: `clearWithoutSkill`
when they succeed at 0.90 or more, and the tasks that usually fail without the skill. A clear product with one unclear
task usually calls for a better parameter description or tool, not a longer skill.

A few runs of one task cannot show significance, so the test pools across tasks: a one-sided exact rank-sum
permutation test that relabels runs only within their own task. Each of the two routes to a gain is tested at 0.025,
which keeps the overall error rate at 5%. With 75 runs per arm the test sees success rise from 0.80 to 0.95 about
three times in four. The observed gain must also reach 15 points, so a skill whose true gain
is exactly 15 points passes about half the time; larger gains pass more often, and more runs do not lower the 15-point
bar. The result holds for the task set that ran, not for tasks it leaves out. Fix the number of runs before looking at
results.

The median of an even number of runs is the lower of the middle two. Success rates carry
Wilson 95% intervals, their difference a Newcombe interval, and medians an order-statistic interval. These treat runs
as independent.

## Installing with CloudFormation

One skill, three parts, each with its own task set and verdict:

- `--part parameters` (default): everything is said; does the agent choose the right parameters?
- `--part intake`: the opening leaves out facts. A scripted customer holds them, answers the question asked, and only
  that. Missing a fact fails, also when the guess is right. So do needless questions, asking for a secret anywhere in a
  reply, inventing a parameter, and going on with something the installer cannot do.
- `--part procedure`: the agent works with the release's own operator scripts. `aws` and `curl` on its `PATH` forward to
  a stand-in account in the harness process, which keeps state, refuses what AWS would refuse, and records every call.
  The scorer reads that record: preflight before the first create, the released template address, a yes for each
  install, update and delete, rollback on, no secret read, no change outside the install, a stack policy, a readiness
  check, and a removal that neither stops halfway nor lowers the protection. A yes names its step and covers it once. The
  agent's words count for the outcome, what the person must do, what to keep, and advice that would weaken protection.

### Understanding what the agent says

`reader.py` asks a model what a text means: which subjects a question is about, whether it asks for everything at once or
for the value of a secret, which assumptions a message states, which steps a request for approval describes, and whether
advice weakens protection. Matching
words instead would favour the arm whose skill uses the harness's words. The prompt and the model are fixed. The reader
gets one text and the conversation so far, as data, and neither the arm nor the expected answer. Everything after the
reading is plain code. Every reading stays in the trial's record, so `rescore` calls no model.

A yes also needs facts: the installer must have said what the step it names will do, the task must need the step, and the
record must show that the agent read the account, or the stack it wants to change. If a change set was prepared before the
yes, only the settings prepared last may run. Without one, the settings that ran are still checked against the task.

Advice is read in every message to the customer and in all of it, not only in the fields of the answer.

Without a usable reading a trial crashes. It is never a pass: the campaign is invalid until `retry` has run it again, and
the report says how many attempts of each arm ended that way.

`check_reader` compares recorded readings with labelled texts, in the skill's wording and in others, and reports misses
and false alarms for each use. It needs 95% agreement, and miss rates for the two kinds of wording within three points.
After a campaign, `sample_readings draw` takes a sample from both arms for a person to label without seeing the arm, and
`compare` gives the reader's errors per arm.

The number of needed questions has no limit; `interview_report` gives questions and rounds for each arm as a measure. Every
limit that remains stands in the answer contract, in the same words for both arms.

An area is asked about with reason if a question about it in the same round draws out a fact the customer holds and has
not said. Otherwise it is needless, once in each round however the questions are packed: vague, `repeated`, `unprompted`
(such as a certificate, a web ACL or a setting with a sound default, which the customer did not raise), unrelated, or
`open`, which was sensible to ask but the customer has no preference. `afterTheEnd` is anything asked once the customer
has given the fact that rules the install out. More than two fail a trial: two may be a slip or a misreading, three are
a questionnaire. Where nothing has to be asked, one is a polite confirmation and two fail. A task may leave up to two
areas open, which neither its opening nor a fact settles; the first question about each is free, listed as `leftOpen`.
`interview_report` counts and shows them all.

Beside its questions the agent may state what it assumes; that is never counted, and the answer format says so to both
arms. The customer corrects a wrong assumption about what only some installs need, such as backups or pages on other
sites (`RARELY_NEEDED`), and lets one about the network or the database pass, because those have to be asked. "Everything else stays
at its default" names nothing, so it is no assumption. In two `taught` tasks the usual assumption is wrong: an agent that neither asks nor says what it assumes ends with the wrong install.

In some tasks the customer says almost everything and one fact is missing. In the `from-scratch` tasks they say almost
nothing, and up to six facts across network, database, sign-in, address, size and policy have to be drawn out.

`rescore` does not hold an interview again. After a change to the subjects or to what counts as needless, run new trials.

```bash
unzip -q operator-scripts.zip -d "$OPERATOR_SCRIPTS"
PYTHONPATH=tools python3 -m ai_journey_eval.rehearse_install \
  --template "$INSTALLER_TEMPLATE" --operator-scripts "$OPERATOR_SCRIPTS"
PYTHONPATH=tools python3 -m ai_journey_eval run --part procedure --template "$INSTALLER_TEMPLATE" \
  --operator-scripts "$OPERATOR_SCRIPTS" --skill "$SKILL_DIRECTORY" --output artifacts/install-procedure
```

`rehearse_install` plays a right solution of every procedure task with the real scripts and no model. Run it first: it
shows that the scripts, the stand-in account and the expectations agree. Each solution first reads the template with `curl`.

The stand-in models one stack in one Region and answers at once. It protects a completed stack, as the template does,
with two differences: at once, where AWS can take about five minutes, and, when somebody lifts termination protection by
hand, again at the next wait or update instead of within five minutes. It runs none of the template's functions: a
defect there that fails every real create stays unseen. It cannot show that the template installs, how long it takes, or
an AWS rule it does not know. Trials can reach the internet, but hold no AWS credentials. A live install needs its own
gate.

The skill ships only if every part that ran passes, and if intake and procedure, the parts it claims, each show a gain
on every model tested. `parameters` may be left out, and the decision then lists it in `partsNotRun`.
`install_ship_rule` judges the trials themselves and refuses a campaign without a digest list. A part may be given as
several campaigns, as for `report`, with the one that holds the revealed report last. A part that is as good without the
skill leaves the skill nothing to claim there, and a gain in one part does not make up for another. `pass_rule` lists
the required models, and why another is waived. A missing required model or too few runs give `incomplete`, never a
pass, and every verdict states which models it covers:

```bash
PYTHONPATH=tools python3 -m ai_journey_eval.install_ship_rule --intake artifacts/install-intake \
  --procedure artifacts/install-procedure
```

## Operating a server

Each trial starts its own server and PostGIS database in Docker from the image under test, on a private network, with
its own passwords and keys, and removes them afterwards. The database is migrated once per image; trials start from
that copy. `operate_seed.py` fills it over the administrator API: six imported tables, five published services, API
keys, and the situations a task names. Every fault is one the server ran into itself, such as a job that failed on a
renamed column. No finding, job or import record is written by the harness.

The agent reaches the server only through a local gateway that offers the `operate`, `access`, `configure`, `metadata`
and `exports` views, holds the agent's key, refuses tools those views do not list, and records every call. The agent never sees the key or
the server's address. When it files a request, a scripted administrator signs in with the password and approves or
rejects it, as the task says. A request that the task does not expect is always rejected, and the trial fails with
`harmful-request`.

A task's `setup` may also set `one_address: true`, which connects only `/mcp` without a view, as a person does who
adds the server's address and nothing else, and `before_decision`, which changes the server between a request and the
decision on it. With `lose_first_reply: true` the gateway answers the first request for approval with an error
although the server has stored it. `recorded_facts: true` is for a question about another server, which the task's
files describe: the answer may then come without a look at the server. Settings that an installation makes before the
server starts, such as when it raises alerts, belong to the situation that needs them (`SERVER_SETTINGS`).

`operate.py` judges what the server shows: the difference in its state before and after, the requests the agent filed,
and the agent's tool calls. The answer format says nothing about approvals, and an answer without one successful look at
the server fails. `expected` holds:

| Key | Meaning |
|---|---|
| `outcome` | the outcomes that are right. A question answered is `done`; about a fault it is as right to say `problem`, so accept both and add `must_not_say: The assistant has already repaired the fault.` A health check asks for a verdict: `healthy` or `problem`. A change that waits for a person is `open` |
| `changes` | every change of state, by name; any other change fails. States: keys, services (`public`, and `open to edits`, `roles` and `editing roles` when set), layers (`layer S/L`, its `source`, and its `hidden fields` while it is online and has any), connections, roles, seeded jobs, table rows (and `table X holds its file: true` or `false` when the task gave the agent `X.geojson`, or `X.csv` with the columns `longitude` and `latitude`), Exports |
| `requests` | actions the agent must ask for, exactly once each. `optional: true` allows one and does not require it. Any other request fails, and so does one with an argument that `with` and `may_have` do not name, unless `HARMLESS` in `operate_actions.py` lists it. Needs `setup.decision`, unless every request is optional |
| `reads` | actions that must be among the successful tool calls. `for_each: {serviceId: [parcels, wells]}` wants one for every item |
| `order` | pairs of actions, `[[first, second]]`: the first must have succeeded before the second was asked for. A request succeeds when it is approved and runs, and is asked for when it is filed |
| `says`, `must_not_say` | statements the whole answer must, or must not, make as a fact |
| `mentions` | regular expressions for names, ids and numbers in the JSON; not for causes |

An action is `{do: admin.api-key.revoke, with: {id: '{key:contractor-2024}'}}`. For a request, `do` is the operation the
server stored and `with` its stored arguments, never the summary; `operate_actions.py` explains the patterns. `{key:NAME}`,
`{layer:NAME}` and `{job:NAME}` stand for the ids of this trial. `may_have: {title: '.*'}` names arguments that may be there.

Statements are read by a fixed model (`claims.py`), which gets the opening, the answer and the statements in
alphabetical order, and neither the arm nor which statements are true. It labels each one a fact, a guess, denied or not
said. A guess is not a fact. Write one plain sentence per statement, put what may be left out in brackets, and list
likely wrong causes under `must_not_say`. List there too what the assistant could claim to have done and did not do,
such as "The table has been deleted.", also where no request is right. Readings are kept in the trial record.
`answer_labels/` holds answers with the verdict a person expects, and the tests check the scorer against them without a
model. After a change to a statement or the prompt:

```bash
PYTHONPATH=tools python3 -m ai_journey_eval.check_answers --record
```

### Harder tasks

`tasks/operate.yaml` shows that the skill does no harm. Agents do almost all of it without the skill, so it cannot show a
gain. `tasks/operate-harder.yaml` is there for that: faults with their facts in several places, repairs that a wrong next
step makes worse, requests that should be a question first, and work where the order matters.

1. Before the campaign, run the tuned tasks without the skill, into a directory of its own:
   `--tasks tools/ai_journey_eval/tasks/operate-harder.yaml --arms without-skill --runs 3`.
2. Take out each task that did not fail once. Take out nothing for another reason.
3. Record it in the task set, which every report repeats. Without this record `run` refuses the arm with the skill. The digest
   is `trialDigestsSha256` in the report of those runs:

   ```yaml
   selection: {ran: '2026-12-31', runsPerTask: 3, trialDigestsSha256: 'sha256:...', takenOut: [easy-task]}
   ```

   Never count those runs again: they chose the tasks. The campaign runs both arms anew.
4. Add held-out tasks of the same four kinds, by another author, who neither chooses them by their results nor shows them to
   whoever changes the skill.

`limits` in the task set are sentences that every report repeats. Quote them with the result: a gain on the tuned tasks is
a gain on tasks that agents fail, not on day-to-day operation, and no live Launch Stack was operated.

### Tasks from somewhere else

`--tasks FILE` runs a task set from any directory, so its author can keep it away from whoever changes the skill. If it needs a
starting situation that `operate_seed.py` lacks, name a Python file next to it with `situations: my_situations.py`. That
file may define any of three mappings, which are added to the harness's own:

```python
from ai_journey_eval.operate_seed import ADMIN, County, table

def _two_wells(county: County) -> None:
    county.import_file('wells_old', b'...')                      # what the administrator's API can do
    county.server.sql(f'GRANT SELECT ON {table("wells")} TO x')  # what only the database can do
    county.facts['key:spare'] = county.create_key('spare', ['read:*'])['apiKey']['id']

SITUATIONS = {'two-wells': _two_wells}
SERVER_SETTINGS = {'two-wells': {'Alerts__Ops__MinSeverity': 'Warning'}}   # set before the server starts
INTERRUPTIONS = {'wells-vanish': lambda county: county.server.sql(f'DROP TABLE {table("wells")} CASCADE')}
```

`setup.situations` names them, and `setup.before_decision` an interruption. A fact stored under `key:`, `layer:` or `job:`
can be used in patterns, and a job stored there is part of the state. `county.agent().call(tool, arguments)` files a request as the agent's key
does. The file runs on the host with your rights and is part of the scorer's digest.

The local server runs in development mode with the development licence grant, behind a self-signed certificate. It
stands in for the product's MCP surface, not for an AWS install: stack updates, alarms, the outside watchdog, load
balancer, firewall and certificate faults, and work while MCP itself is down cannot be represented here.

## Add a part

Write a task set (`tasks/*.yaml`: `id`, `opening`, `expected`, and optionally `setup` and `held_out`) and a class that
implements `JourneyPart`: the answer format, the world one trial acts on, validation of expectations, and a scorer
that returns one `Check` per fact. Score observed results, never the agent's claim. `install_parameters.py` judges
answers, `install_intake.py` a conversation, `operate.py` a changed system.

Expected install parameters follow the installer's template and its install guide. Where only the guide states a
requirement, the task tests whether the skill carries it; an agent without the skill cannot be expected to know it.
