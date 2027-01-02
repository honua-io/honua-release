"""Run an AI-journey evaluation, or judge finished runs.

  PYTHONPATH=tools python3 -m ai_journey_eval run --template TEMPLATE --skill SKILL_DIR --output artifacts/NAME
  PYTHONPATH=tools python3 -m ai_journey_eval run --part intake --template TEMPLATE --skill SKILL_DIR --output artifacts/NAME
  PYTHONPATH=tools python3 -m ai_journey_eval run --part procedure --template TEMPLATE --operator-scripts DIR ...
  PYTHONPATH=tools python3 -m ai_journey_eval run --server-image IMAGE --skill SKILL_DIR --output artifacts/NAME
  PYTHONPATH=tools python3 -m ai_journey_eval run --installed-url URL --skill SKILL_DIR --output artifacts/NAME
  PYTHONPATH=tools python3 -m ai_journey_eval retry artifacts/NAME --server-image IMAGE
  PYTHONPATH=tools python3 -m ai_journey_eval report artifacts/NAME [artifacts/OTHER ...]
  PYTHONPATH=tools python3 -m ai_journey_eval rescore artifacts/NAME --template TEMPLATE --output artifacts/NEW
  PYTHONPATH=tools python3 -m ai_journey_eval clean artifacts/NAME --installed-url URL
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
import hashlib
from itertools import product
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from ai_journey_eval.agents import AGENTS
from ai_journey_eval.campaign import CRASHED, Campaign, host_paths_to_hide, plan_trials, run_trials, tree_digest
from ai_journey_eval.candidate_binding import CASE_RESULTS_FILE, CandidateBinding
from ai_journey_eval.install_intake import InstallIntake
from ai_journey_eval.install_parameters import InstallParameters
from ai_journey_eval.install_procedure import InstallProcedure
from ai_journey_eval.journey import ARMS, WITH_SKILL, WITHOUT_SKILL, JourneyPart, TaskSet, load_task_set
from ai_journey_eval.operate import Operate
from ai_journey_eval.operate_installed import (KeyFiles, OperateInstalled, connect, name_for_a_run, remove_leftovers,
                                               tasks_of_run)
from ai_journey_eval.pass_rule import (CHOSEN_TASKS_RULE, INVALID, OTHER_CODE, PART_RULES, PASS, REQUIRED_MODELS, SEALED, SHARED_RULE,
                                       WAIVED_MODELS, PassRule, Terms, execution_problems, judge, rule_code_digest, split_summary,
                                       trial_key)
from ai_journey_eval.reader import OpusReader, ReadingError, RecordedReader
from ai_journey_eval.recorded_campaigns import load_campaigns
from ai_journey_eval.rescore import rescore_trial
from ai_journey_eval.sample_statistics import difference_interval
from ai_journey_eval.sandbox import require_maskable
from ai_journey_eval.trial_seal import break_seal, require_unchanged, seal_campaign

TASK_SETS = Path(__file__).parent / 'tasks'
CAMPAIGN_SCHEMA = 'honua.ai-journey-campaign/v1'
DEFAULT_RUNS = 3
RUNS_BY_PART = {'intake': 4, 'procedure': 4}  # their smaller task sets need more runs for a verdict
DEFAULT_WORKERS = 4
MAX_CRASH_RETRIES = 1
SHARED_SCORER_FILES = tuple(Path(__file__).with_name(name) for name in ('journey.py', 'campaign.py', 'rescore.py'))
INSTALL_TASK_SETS = {'parameters': 'install-parameters.yaml', 'intake': 'install-intake.yaml',
                     'procedure': 'install-procedure.yaml'}
AGENT_KEY_FILE, HARNESS_KEY_FILE = 'HONUA_EVAL_AGENT_KEY_FILE', 'HONUA_EVAL_HARNESS_KEY_FILE'


def _file_digest(*paths: Path) -> str:
    return 'sha256:' + hashlib.sha256(b'\0'.join(path.read_bytes() for path in paths)).hexdigest()


def _cli_version(command: str) -> str:
    return subprocess.run([command, '--version'], capture_output=True, text=True, check=True).stdout.strip()


def _scorer_digest(part: JourneyPart) -> str:
    return _file_digest(*SHARED_SCORER_FILES, *part.scorer_files())


def _agents(models: Iterable[str]) -> dict[str, dict[str, str]]:
    return {'models': {name: AGENTS[name].model for name in models},
            'cliVersions': {'claude': _cli_version('claude'), 'codex': _cli_version('codex')}}


def _install_part(arguments: argparse.Namespace) -> JourneyPart:
    if (arguments.part == 'procedure') != (arguments.operator_scripts is not None):
        raise SystemExit('--operator-scripts belongs to --part procedure')
    if arguments.part == 'procedure':
        return InstallProcedure(arguments.template, arguments.operator_scripts, arguments.reader())
    if arguments.part == 'intake':
        return InstallIntake(arguments.template, arguments.reader())
    return InstallParameters(arguments.template)


def _recorded_run_name(arguments: argparse.Namespace) -> str | None:
    """`retry` and `rescore` go on with the names that the agents were given."""
    directory = getattr(arguments, 'directory', None)
    return json.loads((directory / 'campaign.json').read_bytes())['nameOfRun'] if directory else None


def _load_part(arguments: argparse.Namespace) -> tuple[Path, TaskSet, JourneyPart]:
    if arguments.server_image:
        path = arguments.tasks or TASK_SETS / 'operate.yaml'
        task_set = load_task_set(path)
        part = Operate(arguments.server_image, task_set.situations)
    elif arguments.installed_url:
        arguments.workers = 1  # Trials share the server, and one person decides.
        path = arguments.tasks or TASK_SETS / 'operate-installed.yaml'
        run_name = _recorded_run_name(arguments) or name_for_a_run()
        keys = KeyFiles(Path(os.environ[AGENT_KEY_FILE]), Path(os.environ[HARNESS_KEY_FILE]))
        task_set, part = tasks_of_run(load_task_set(path), run_name), OperateInstalled(arguments.installed_url, keys, run_name)
    else:
        path = arguments.tasks or TASK_SETS / INSTALL_TASK_SETS[arguments.part]
        task_set, part = load_task_set(path), _install_part(arguments)
        if task_set.blocked:
            raise SystemExit(f'no Honua server runs in this part, so no server fault can block {", ".join(sorted(task_set.blocked))}')
    for task in task_set.tasks:
        part.validate(task)
    return path, task_set, part


def _about_tasks(task_set: TaskSet) -> dict:
    return {'heldOut': [task.id for task in task_set.tasks if task.held_out],
            'taught': [task.id for task in task_set.tasks if task.taught], 'blocked': dict(task_set.blocked),
            'changedAfterResults': list(task_set.changed_after_results), 'limits': list(task_set.limits),
            'selection': task_set.selection}


def _rule(arguments: argparse.Namespace, task_set: TaskSet) -> PassRule:
    if task_set.chosen_for_failures:
        return CHOSEN_TASKS_RULE
    return SHARED_RULE if arguments.server_image else PART_RULES.get(arguments.part, SHARED_RULE)


def _require_selection(task_set: TaskSet, arms: list[str]) -> None:
    if task_set.chosen_for_failures and not task_set.selection and set(arms) != {WITHOUT_SKILL}:
        raise SystemExit('these tasks have not been chosen yet: run them with --arms without-skill, take out those that never '
                         'fail, and record that under `selection` in the task set')


def _paths_to_hide(*inputs: Path | None) -> tuple[Path, ...]:
    hidden = (*host_paths_to_hide(), *(path.resolve() for path in inputs if path))
    require_maskable(hidden)
    return hidden


def run(arguments: argparse.Namespace) -> int:
    tasks, task_set, part = _load_part(arguments)
    if not (arguments.skill / 'SKILL.md').is_file():
        raise SystemExit(f'{arguments.skill} holds no SKILL.md')
    _require_selection(task_set, arguments.arms)
    count = arguments.runs or RUNS_BY_PART.get(arguments.part, DEFAULT_RUNS)
    runs = range(arguments.first_run, arguments.first_run + count)
    planned = plan_trials(task_set, list(product(arguments.models, arguments.arms)), runs)
    hidden = _paths_to_hide(arguments.template, arguments.operator_scripts, arguments.skill, arguments.output)
    arguments.output.mkdir(parents=True)
    skill = arguments.output / 'skill'
    shutil.copytree(arguments.skill, skill)
    campaign = Campaign(part, task_set, skill, hidden, arguments.output)
    header = {'schema': CAMPAIGN_SCHEMA, 'startedAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
              'taskSetSha256': _file_digest(tasks), **part.identity(),
              'scorerSha256': _scorer_digest(part), **_about_tasks(task_set),
              'answerContract': part.answer_contract, 'skillSha256': tree_digest(skill),
              'passRule': _rule(arguments, task_set).declared(),
              'passRuleSha256': rule_code_digest(),
              **_agents(arguments.models),
              'planned': planned}
    (arguments.output / 'campaign.json').write_text(json.dumps(header, indent=2) + '\n', encoding='utf-8')
    run_trials(campaign, planned, arguments.workers)
    seal_campaign(arguments.output)
    return _sealed_report_of(arguments.output)


def _keep_crash(output: Path, name: str) -> None:
    attempt, crashes = output / 'trials' / name, output / CRASHED / name
    if attempt.is_dir():
        crashes.mkdir(parents=True, exist_ok=True)
        attempt.rename(crashes / str(1 + len(list(crashes.iterdir()))))


def retry(arguments: argparse.Namespace) -> int:
    """Run the trials that left no score again. There is nothing to choose by, and every crash stays on record."""
    tasks, task_set, part = _load_part(arguments)
    output = arguments.directory
    require_unchanged(output)
    header = json.loads((output / 'campaign.json').read_bytes())
    unchanged = {'taskSetSha256': _file_digest(tasks), 'scorerSha256': _scorer_digest(part), **part.identity(),
                 **_agents(header['models']), 'skillSha256': tree_digest(output / 'skill')}
    for name, value in unchanged.items():
        if header.get(name) != value:
            raise SystemExit(f'the trials cannot be repeated: {name} differs')
    records = [json.loads(path.read_bytes()) for path in sorted(output.glob('trials/*/trial.json'))]
    hidden = _paths_to_hide(arguments.template, arguments.operator_scripts, output)
    by_key = {trial_key(trial): trial for trial in records}
    scored = {key for key, trial in by_key.items() if trial['status'] != CRASHED}
    unscored = [trial for trial in header['planned'] if trial_key(trial) not in scored]
    for trial in unscored:
        key = trial_key(trial)
        name = '-'.join(map(str, key))
        crashes = output / CRASHED / name
        previous = sum(1 for _ in crashes.iterdir()) if crashes.is_dir() else 0
        if by_key.get(key, {}).get('status') == CRASHED and previous >= MAX_CRASH_RETRIES:
            raise SystemExit(f'retry limit reached ({MAX_CRASH_RETRIES}) for {name}')
    break_seal(output)
    for trial in unscored:
        _keep_crash(output, '-'.join(map(str, trial_key(trial))))
    run_trials(Campaign(part, task_set, output / 'skill', hidden, output), unscored, arguments.workers)
    seal_campaign(output)
    return _sealed_report_of(output)


def _require_same_kinds_of_task(header: dict, task_set: TaskSet) -> None:
    """Which tasks were hidden, count for the gain or could not be done was settled before the trials. Whoever marks a task
    afterwards has seen how it ended."""
    for name in ('heldOut', 'taught', 'blocked'):
        if changed := sorted(set(header.get(name, ())) ^ set(_about_tasks(task_set)[name])):
            raise SystemExit(f'{name} is not what it was when the trials ran: {", ".join(changed)}; rescore with the marks '
                             'of that time, or run a new campaign')


def rescore(arguments: argparse.Namespace) -> int:
    tasks_path, task_set, part = _load_part(arguments)
    require_unchanged(arguments.directory)
    header = json.loads((arguments.directory / 'campaign.json').read_bytes())
    if any(header.get(name) != value for name, value in part.identity().items()):
        raise SystemExit('the runs used another installer template or server image')
    if header['answerContract'] != part.answer_contract:
        raise SystemExit('the agents were asked for another answer format')
    _require_same_kinds_of_task(header, task_set)
    tasks = {task.id: task for task in task_set.tasks}
    if {trial['task'] for trial in header['planned']} != tasks.keys():
        raise SystemExit('the runs do not cover exactly the tasks of this task set')
    recorded = (json.loads(path.read_bytes()) for path in sorted(arguments.directory.glob('trials/*/trial.json')))
    records = [rescore_trial(record, tasks, part) for record in recorded]
    arguments.output.mkdir(parents=True)
    for record in records:
        directory = arguments.output / 'trials' / '-'.join(map(str, trial_key(record)))
        directory.mkdir(parents=True)
        (directory / 'trial.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    if (arguments.directory / CRASHED).is_dir():
        shutil.copytree(arguments.directory / CRASHED, arguments.output / CRASHED)
    header |= {'taskSetSha256': _file_digest(tasks_path), 'scorerSha256': _scorer_digest(part),
               **_about_tasks(task_set), 'rescoredFrom': str(arguments.directory)}
    (arguments.output / 'campaign.json').write_text(json.dumps(header, indent=2) + '\n', encoding='utf-8')
    seal_campaign(arguments.output)
    return _sealed_report_of(arguments.output)


def _sealed_report(trials: list[dict], held_out: frozenset[str]) -> dict:
    """Held-out tasks show in no number: whoever improves the skill reads this report."""
    return {'verdict': SEALED, 'heldOutTasks': len(held_out),
            'tuned': split_summary([trial for trial in trials if trial['task'] not in held_out])}


def _with_difference(arms: dict[str, dict]) -> dict:
    counts = [(arms[arm]['successes'], arms[arm]['runs']) for arm in (WITHOUT_SKILL, WITH_SKILL)]
    (before, _), (after, runs) = counts
    return arms | {'successDifference': round((after - before) / runs, 4), 'successDifferenceInterval95': difference_interval(*counts)}


def _revealed_report(planned: list[dict], trials: list[dict], terms: Terms) -> dict:
    def on(tasks: frozenset[str]) -> dict:
        return {model: _with_difference(arms) for model, arms in
                split_summary([trial for trial in trials if trial['task'] in tasks]).items()}

    without_taught = {'heldOutWithoutTaughtTasks': on(terms.held_out - terms.taught)} if terms.held_out & terms.taught else {}
    return judge(planned, trials, terms) | {
        'tuned': split_summary([trial for trial in trials if trial['task'] not in terms.held_out]),
        'heldOut': on(terms.held_out)} | without_taught


def _reader_failures(directories: list[Path]) -> Counter:
    """Attempts of each arm without a score because the reader gave no usable reading. None of them can count as a pass."""
    records = [path for directory in directories
               for path in (*directory.glob('trials/*/trial.json'), *directory.glob(f'{CRASHED}/*/*/trial.json'))]
    return Counter(record['arm'] for record in map(json.loads, map(Path.read_bytes, records))
                   if str(record.get('error')).startswith(ReadingError.__name__))


def _rescored_from(directories: list[Path]) -> dict[str, str]:
    """Which of the joined campaigns were scored again after their trials, and from which records."""
    plans = {str(directory): json.loads((directory / 'campaign.json').read_bytes()) for directory in directories}
    return {name: plan['rescoredFrom'] for name, plan in plans.items() if plan.get('rescoredFrom')}


def _candidate_binding(arguments: argparse.Namespace) -> CandidateBinding | None:
    if not arguments.lock:
        return None
    return CandidateBinding(arguments.lock.read_bytes(), arguments.skill_sha256, arguments.evidence_url)


def _sealed_report_of(directory: Path) -> int:
    return report(argparse.Namespace(directories=[directory], reveal_held_out=False, lock=None))


def report(arguments: argparse.Namespace) -> int:
    directories, last = arguments.directories, arguments.directories[-1]
    (last / CASE_RESULTS_FILE).unlink(missing_ok=True)
    binding = _candidate_binding(arguments)
    seals = {str(directory): require_unchanged(directory) for directory in directories}
    planned, trials, terms = load_campaigns(directories)
    plans = [json.loads((directory / 'campaign.json').read_bytes()) for directory in directories]
    if problems := binding.problems(plans, seals) if binding else []:
        result = {'verdict': INVALID, 'problems': problems, 'models': {}}
    elif not terms.held_out or execution_problems(planned, trials):
        result = judge(planned, trials, terms)
    elif arguments.reveal_held_out:
        result = _revealed_report(planned, trials, terms)
    else:
        result = _sealed_report(trials, terms.held_out)
    result['crashedAttempts'] = sum(1 for directory in directories for _ in directory.glob(f'{CRASHED}/*/*'))
    if failures := _reader_failures(directories):
        by_arm = ', '.join(f'{count} {arm}' for arm, count in sorted(failures.items()))
        result['readerFailures'] = (f'{failures.total()} attempts ({by_arm}) have no score because the reader gave no usable reading; '
                                    'they are never passes, and the verdict stays invalid until they are run again')
    header = plans[-1]
    result |= {'trialDigestsSha256': seals, 'modelIds': header['models'], 'requiredModels': REQUIRED_MODELS, 'waivedModels': WAIVED_MODELS,
               'passRuleCode': 'as declared' if terms.same_code else OTHER_CODE, 'taughtTasks': sorted(
                   terms.taught if arguments.reveal_held_out else terms.taught - terms.held_out),
               'rescoredFrom': _rescored_from(directories),
               'tasksBlockedByAServerFault': header.get('blocked', {}),
               'scoringChangedAfterResults': header.get('changedAfterResults', []), 'limits': header.get('limits', []),
               'selection': header.get('selection')}
    text = json.dumps(result, indent=2) + '\n'
    (last / 'report.json').write_text(text, encoding='utf-8')
    if seals[str(last)]:
        seal_campaign(last)
    if binding:
        binding.write_case_results(last, plans, result)
    print(text, end='')
    return 0 if result['verdict'] == PASS else 1


def clean(arguments: argparse.Namespace) -> int:
    left = remove_leftovers(connect(arguments.installed_url, Path(os.environ[HARNESS_KEY_FILE])), arguments.directory)
    print('\n'.join(('still on the server:', *left)) if left else 'nothing is left')
    return 1 if left else 0


def _positive(text: str) -> int:
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return value


def _add_part_inputs(command: argparse.ArgumentParser) -> None:
    subject = command.add_mutually_exclusive_group(required=True)
    subject.add_argument('--template', type=Path, help='installer template: judge the part of the install named by --part')
    subject.add_argument('--server-image', help='server image in the local Docker: judge operating it through MCP')
    subject.add_argument('--installed-url', help='address of an installed server: judge operating it through MCP. '
                         f'{AGENT_KEY_FILE} and {HARNESS_KEY_FILE} name the files with the two API keys')
    command.add_argument('--part', choices=sorted(INSTALL_TASK_SETS), default='parameters', help='with --template')
    command.add_argument('--operator-scripts', type=Path, help='unpacked operator-scripts archive, for --part procedure')
    command.add_argument('--tasks', type=Path, help="default: the part's own task set")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)
    runner = commands.add_parser('run', help='run trials, then judge them')
    _add_part_inputs(runner)
    runner.add_argument('--skill', type=Path, required=True)
    runner.add_argument('--output', type=Path, required=True, help='new directory under artifacts/')
    runner.add_argument('--models', nargs='+', choices=sorted(AGENTS), default=list(REQUIRED_MODELS))
    runner.add_argument('--arms', nargs='+', choices=ARMS, default=list(ARMS))
    runner.add_argument('--runs', type=_positive, help='per task and arm; default: enough for a verdict')
    runner.add_argument('--first-run', type=_positive, default=1, help='number of the first run, to extend a campaign')
    runner.add_argument('--workers', type=_positive, default=DEFAULT_WORKERS)
    runner.set_defaults(action=run, reader=OpusReader)
    repeater = commands.add_parser('retry', help='run the trials of a run that left no score again')
    repeater.add_argument('directory', type=Path)
    _add_part_inputs(repeater)
    repeater.add_argument('--workers', type=_positive, default=DEFAULT_WORKERS)
    repeater.set_defaults(action=retry, reader=OpusReader)
    scorer = commands.add_parser('rescore', help='score recorded answers again after a scoring fix, without new runs')
    scorer.add_argument('directory', type=Path)
    _add_part_inputs(scorer)
    scorer.add_argument('--output', type=Path, required=True)
    scorer.set_defaults(action=rescore, reader=RecordedReader)
    judge_runs = commands.add_parser('report', help='judge one or more finished runs of the same task set')
    judge_runs.add_argument('directories', type=Path, nargs='+')
    judge_runs.add_argument('--reveal-held-out', action='store_true', help='only when the skill is final')
    judge_runs.add_argument('--lock', type=Path, help='candidate-lock.json to bind case-results.json to')
    judge_runs.add_argument('--skill-sha256', help='expected skill tree digest (required with --lock)')
    judge_runs.add_argument('--evidence-url', help='honua-io Actions run URL for this evaluation (required with --lock)')
    judge_runs.set_defaults(action=report)
    cleaner = commands.add_parser('clean', help='remove what a run that was cut short left on an installed server')
    cleaner.add_argument('directory', type=Path)
    cleaner.add_argument('--installed-url', required=True)
    cleaner.set_defaults(action=clean)
    arguments = parser.parse_args(argv)
    return arguments.action(arguments)


if __name__ == '__main__':
    sys.exit(main())
