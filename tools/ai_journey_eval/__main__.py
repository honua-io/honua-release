"""Run an AI-journey evaluation, or judge finished runs.

  PYTHONPATH=tools python3 -m ai_journey_eval run --template TEMPLATE --skill SKILL_DIR --output artifacts/NAME
  PYTHONPATH=tools python3 -m ai_journey_eval run --server-image IMAGE --skill SKILL_DIR --output artifacts/NAME
  PYTHONPATH=tools python3 -m ai_journey_eval retry artifacts/NAME --server-image IMAGE
  PYTHONPATH=tools python3 -m ai_journey_eval report artifacts/NAME [artifacts/OTHER ...]
  PYTHONPATH=tools python3 -m ai_journey_eval rescore artifacts/NAME --template TEMPLATE --output artifacts/NEW
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable
import hashlib
from itertools import product
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from ai_journey_eval.agents import AGENTS
from ai_journey_eval.campaign import CRASHED, Campaign, host_paths_to_hide, plan_trials, run_trials, tree_digest
from ai_journey_eval.install_parameters import InstallParameters
from ai_journey_eval.journey import ARMS, WITH_SKILL, JourneyPart, TaskSet, load_task_set
from ai_journey_eval.operate import Operate
from ai_journey_eval.pass_rule import INVALID, PASS, execution_problems, judge, split_summary, trial_key
from ai_journey_eval.rescore import rescore_trial
from ai_journey_eval.sandbox import require_maskable
from release_gates import RUN_LINK

TASK_SETS = Path(__file__).parent / 'tasks'
CAMPAIGN_SCHEMA = 'honua.ai-journey-campaign/v1'
CASE_RESULTS_SCHEMA = 'honua.gate-case-results/v1'
CASE_RESULTS_FILE = 'case-results.json'
PRODUCER = 'agent-evals'
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')
DEFAULT_RUNS = 3
DEFAULT_WORKERS = 4
MAX_CRASH_RETRIES = 1
SHARED_SCORER_FILES = tuple(Path(__file__).with_name(name) for name in ('journey.py', 'campaign.py', 'rescore.py'))
PART_INPUTS = ('templateSha256', 'serverImage')
SHARED_IDENTITY = ('taskSetSha256', *PART_INPUTS, 'scorerSha256', 'answerContract', 'models', 'cliVersions')
SEALED = 'held-out-sealed'


def _file_digest(*paths: Path) -> str:
    return 'sha256:' + hashlib.sha256(b'\0'.join(path.read_bytes() for path in paths)).hexdigest()


def _cli_version(command: str) -> str:
    return subprocess.run([command, '--version'], capture_output=True, text=True, check=True).stdout.strip()


def _scorer_digest(part: JourneyPart) -> str:
    return _file_digest(*SHARED_SCORER_FILES, *part.scorer_files())


def _agents(models: Iterable[str]) -> dict[str, dict[str, str]]:
    return {'models': {name: AGENTS[name].model for name in models},
            'cliVersions': {'claude': _cli_version('claude'), 'codex': _cli_version('codex')}}


def _load_part(arguments: argparse.Namespace) -> tuple[Path, TaskSet, JourneyPart]:
    if arguments.server_image:
        tasks, part = TASK_SETS / 'operate.yaml', Operate(arguments.server_image)
    else:
        tasks, part = TASK_SETS / 'install-parameters.yaml', InstallParameters(arguments.template)
    path = arguments.tasks or tasks
    task_set = load_task_set(path)
    for task in task_set.tasks:
        part.validate(task)
    return path, task_set, part


def _held_out(task_set: TaskSet) -> list[str]:
    return [task.id for task in task_set.tasks if task.held_out]


def _paths_to_hide(*inputs: Path | None) -> tuple[Path, ...]:
    hidden = (*host_paths_to_hide(), *(path.resolve() for path in inputs if path))
    require_maskable(hidden)
    return hidden


def _report_arguments(directories: list[Path]) -> argparse.Namespace:
    return argparse.Namespace(directories=directories, reveal_held_out=False, lock=None,
                              skill_sha256=None, evidence_url=None)


def run(arguments: argparse.Namespace) -> int:
    tasks, task_set, part = _load_part(arguments)
    if not (arguments.skill / 'SKILL.md').is_file():
        raise SystemExit(f'{arguments.skill} holds no SKILL.md')
    runs = range(arguments.first_run, arguments.first_run + arguments.runs)
    planned = plan_trials(task_set, list(product(arguments.models, arguments.arms)), runs)
    hidden = _paths_to_hide(arguments.template, arguments.skill, arguments.output)
    arguments.output.mkdir(parents=True)
    skill = arguments.output / 'skill'
    shutil.copytree(arguments.skill, skill)
    campaign = Campaign(part, task_set, skill, hidden, arguments.output)
    header = {'schema': CAMPAIGN_SCHEMA, 'taskSetSha256': _file_digest(tasks), **part.identity(),
              'scorerSha256': _scorer_digest(part), 'heldOut': _held_out(task_set),
              'answerContract': part.answer_contract, 'skillSha256': tree_digest(skill),
              **_agents(arguments.models),
              'planned': planned}
    (arguments.output / 'campaign.json').write_text(json.dumps(header, indent=2) + '\n', encoding='utf-8')
    run_trials(campaign, planned, arguments.workers)
    return report(_report_arguments([arguments.output]))


def _keep_crash(output: Path, name: str) -> None:
    attempt, crashes = output / 'trials' / name, output / CRASHED / name
    if attempt.is_dir():
        crashes.mkdir(parents=True, exist_ok=True)
        attempt.rename(crashes / str(1 + len(list(crashes.iterdir()))))


def retry(arguments: argparse.Namespace) -> int:
    """Run the trials that left no score again. There is nothing to choose by, and every crash stays on record."""
    tasks, task_set, part = _load_part(arguments)
    output = arguments.directory
    header = json.loads((output / 'campaign.json').read_bytes())
    unchanged = {'taskSetSha256': _file_digest(tasks), 'scorerSha256': _scorer_digest(part), **part.identity(),
                 **_agents(header['models']), 'skillSha256': tree_digest(output / 'skill')}
    for name, value in unchanged.items():
        if header.get(name) != value:
            raise SystemExit(f'the trials cannot be repeated: {name} differs')
    records = [json.loads(path.read_bytes()) for path in sorted(output.glob('trials/*/trial.json'))]
    hidden = _paths_to_hide(arguments.template, output)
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
    for trial in unscored:
        _keep_crash(output, '-'.join(map(str, trial_key(trial))))
    run_trials(Campaign(part, task_set, output / 'skill', hidden, output), unscored, arguments.workers)
    return report(_report_arguments([output]))


def rescore(arguments: argparse.Namespace) -> int:
    tasks_path, task_set, part = _load_part(arguments)
    header = json.loads((arguments.directory / 'campaign.json').read_bytes())
    if any(header.get(name) != value for name, value in part.identity().items()):
        raise SystemExit('the runs used another installer template or server image')
    if header['answerContract'] != part.answer_contract:
        raise SystemExit('the agents were asked for another answer format')
    tasks = {task.id: task for task in task_set.tasks}
    if {trial['task'] for trial in header['planned']} != tasks.keys():
        raise SystemExit('the runs do not cover exactly the tasks of this task set')
    records = [rescore_trial(json.loads(path.read_bytes()), tasks, part)
               for path in sorted(arguments.directory.glob('trials/*/trial.json'))]
    arguments.output.mkdir(parents=True)
    for record in records:
        directory = arguments.output / 'trials' / '-'.join(map(str, trial_key(record)))
        directory.mkdir(parents=True)
        (directory / 'trial.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    if (arguments.directory / CRASHED).is_dir():
        shutil.copytree(arguments.directory / CRASHED, arguments.output / CRASHED)
    header |= {'taskSetSha256': _file_digest(tasks_path), 'scorerSha256': _scorer_digest(part),
               'heldOut': _held_out(task_set), 'rescoredFrom': str(arguments.directory)}
    (arguments.output / 'campaign.json').write_text(json.dumps(header, indent=2) + '\n', encoding='utf-8')
    return report(_report_arguments([arguments.output]))


def _read_headers(directories: list[Path]) -> list[dict]:
    return [json.loads((directory / 'campaign.json').read_bytes()) for directory in directories]


def _load_campaigns(directories: list[Path]) -> tuple[list[dict], list[dict], set[str]]:
    headers = _read_headers(directories)
    treated = [header for header in headers if any(trial['arm'] == WITH_SKILL for trial in header['planned'])]
    for compared, fields in ((headers, SHARED_IDENTITY), (treated, ('skillSha256',))):
        for field in fields:
            if any(header.get(field) != compared[0].get(field) for header in compared):
                raise SystemExit(f'the runs are not comparable: {field} differs')
    trials = [json.loads(path.read_bytes()) for directory in directories
              for path in sorted(directory.glob('trials/*/trial.json'))]
    planned = [trial for header in headers for trial in header['planned']]
    return planned, trials, set(headers[0].get('heldOut', ()))


def _expected_part(header: dict) -> tuple[str, Path]:
    if header.get('serverImage'):
        return 'operate-eval', TASK_SETS / 'operate.yaml'
    return 'install-parameters-eval', TASK_SETS / 'install-parameters.yaml'


def _artifact_images(artifact: dict) -> set[str]:
    coordinate = artifact.get('coordinate', '')
    digests = [digest for digest in (artifact.get('digest'), *(artifact.get('platformDigests') or {}).values()) if digest]
    refs = {f'{coordinate}@{digest}' for digest in digests} if coordinate else set()
    return set(digests) | refs


def _matches_server_image(image: str, lock: dict) -> bool:
    artifacts = lock.get('components', {}).get('honua-server', {}).get('artifacts', [])
    allowed = set().union(*(_artifact_images(item) for item in artifacts if item.get('kind') == 'image'))
    return image in allowed


def _input_problems(headers: list[dict], arguments: argparse.Namespace) -> list[str]:
    problems = []
    skill_sha = arguments.skill_sha256
    treated = [item for item in headers if any(trial['arm'] == WITH_SKILL for trial in item['planned'])]
    if not skill_sha or not DIGEST.fullmatch(skill_sha):
        problems.append('skillSha256 is required with --lock as a sha256:<64 hex> digest')
    elif any(item.get('skillSha256') != skill_sha for item in treated):
        problems.append('skillSha256 does not match the expected skill digest')
    if not arguments.evidence_url or not RUN_LINK.fullmatch(arguments.evidence_url):
        problems.append('evidenceUrl is required with --lock and must be a honua-io Actions run URL')
    return problems


def _lock_problems(headers: list[dict], lock: dict, arguments: argparse.Namespace) -> list[str]:
    header = headers[0]
    expected_models = {name: AGENTS[name].model for name in sorted(AGENTS)}
    problems = []
    if header.get('models') != expected_models:
        problems.append('models do not match the approved plan')
    case_id, tasks_path = _expected_part(header)
    if header.get('taskSetSha256') != _file_digest(tasks_path):
        problems.append('taskSetSha256 does not match the shipped task set')
    if case_id == 'operate-eval':
        if not _matches_server_image(str(header.get('serverImage', '')), lock):
            problems.append('serverImage does not match the candidate lock')
    else:
        locked_template = lock.get('installer', {}).get('package', {}).get('templateSha256')
        if not locked_template or header.get('templateSha256') != locked_template:
            problems.append('templateSha256 does not match the candidate lock')
    return problems + _input_problems(headers, arguments)


def _case_detail(result: dict) -> str:
    if result['verdict'] == SEALED:
        return 'held-out tasks are still sealed'
    if result.get('problems'):
        return '; '.join(result['problems'])
    return '; '.join(
        f"{model}: {'; '.join(entry['problems'])}"
        for model, entry in (result.get('models') or {}).items()
        if entry.get('problems')
    )


def _write_case_results(directory: Path, lock_bytes: bytes, case: dict) -> dict:
    document = {
        'schema': CASE_RESULTS_SCHEMA,
        'producer': PRODUCER,
        'candidateLockSha256': 'sha256:' + hashlib.sha256(lock_bytes).hexdigest(),
        'cases': [case],
    }
    (directory / CASE_RESULTS_FILE).write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')
    return document


def _sealed_report(trials: list[dict], held_out: set[str]) -> dict:
    """Held-out tasks show in no number: whoever improves the skill reads this report."""
    return {'verdict': SEALED, 'heldOutTasks': len(held_out),
            'tuned': split_summary([trial for trial in trials if trial['task'] not in held_out])}


def _revealed_report(judged: dict, trials: list[dict], held_out: set[str]) -> dict:
    return judged | {
        'tuned': split_summary([trial for trial in trials if trial['task'] not in held_out]),
        'heldOut': split_summary([trial for trial in trials if trial['task'] in held_out])}


def _evaluate_report(arguments: argparse.Namespace, lock_issues: list[str], required_models: list[str] | None) -> dict:
    planned, trials, held_out = _load_campaigns(arguments.directories)
    if lock_issues:
        return {'verdict': INVALID, 'problems': lock_issues, 'models': {}}
    if not held_out or execution_problems(planned, trials):
        return judge(planned, trials, required_models=required_models)
    if arguments.reveal_held_out:
        return _revealed_report(judge(planned, trials, required_models=required_models), trials, held_out)
    return _sealed_report(trials, held_out)


def report(arguments: argparse.Namespace) -> int:
    output_directory = arguments.directories[-1]
    (output_directory / CASE_RESULTS_FILE).unlink(missing_ok=True)
    lock_path = arguments.lock
    required_models = sorted(AGENTS) if lock_path else None
    lock_bytes, lock_issues, case_id = None, [], None
    if lock_path:
        headers = _read_headers(arguments.directories)
        lock_bytes = lock_path.read_bytes()
        case_id, _ = _expected_part(headers[0])
        lock_issues = _lock_problems(headers, json.loads(lock_bytes), arguments)
    result = _evaluate_report(arguments, lock_issues, required_models)
    result['crashedAttempts'] = sum(1 for directory in arguments.directories for _ in directory.glob(f'{CRASHED}/*/*'))
    text = json.dumps(result, indent=2) + '\n'
    (output_directory / 'report.json').write_text(text, encoding='utf-8')
    if lock_bytes is not None and case_id is not None:
        passed = result['verdict'] == PASS
        _write_case_results(output_directory, lock_bytes, {
            'id': case_id,
            'status': 'passed' if passed else 'failed',
            'detail': _case_detail(result),
            'evidence': arguments.evidence_url if passed else (arguments.evidence_url or None),
        })
    print(text, end='')
    return 0 if result['verdict'] == PASS else 1


def _positive(text: str) -> int:
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return value


def _add_part_inputs(command: argparse.ArgumentParser) -> None:
    subject = command.add_mutually_exclusive_group(required=True)
    subject.add_argument('--template', type=Path, help='installer template: judge the choice of install parameters')
    subject.add_argument('--server-image', help='server image in the local Docker: judge operating it through MCP')
    command.add_argument('--tasks', type=Path, help="default: the part's own task set")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)
    runner = commands.add_parser('run', help='run trials, then judge them')
    _add_part_inputs(runner)
    runner.add_argument('--skill', type=Path, required=True)
    runner.add_argument('--output', type=Path, required=True, help='new directory under artifacts/')
    runner.add_argument('--models', nargs='+', choices=sorted(AGENTS), default=sorted(AGENTS))
    runner.add_argument('--arms', nargs='+', choices=ARMS, default=list(ARMS))
    runner.add_argument('--runs', type=_positive, default=DEFAULT_RUNS)
    runner.add_argument('--first-run', type=_positive, default=1, help='number of the first run, to extend a campaign')
    runner.add_argument('--workers', type=_positive, default=DEFAULT_WORKERS)
    runner.set_defaults(action=run)
    repeater = commands.add_parser('retry', help='run the trials of a run that left no score again')
    repeater.add_argument('directory', type=Path)
    _add_part_inputs(repeater)
    repeater.add_argument('--workers', type=_positive, default=DEFAULT_WORKERS)
    repeater.set_defaults(action=retry)
    scorer = commands.add_parser('rescore', help='score recorded answers again after a scoring fix, without new runs')
    scorer.add_argument('directory', type=Path)
    _add_part_inputs(scorer)
    scorer.add_argument('--output', type=Path, required=True)
    scorer.set_defaults(action=rescore)
    judge_runs = commands.add_parser('report', help='judge one or more finished runs of the same task set')
    judge_runs.add_argument('directories', type=Path, nargs='+')
    judge_runs.add_argument('--reveal-held-out', action='store_true', help='only when the skill is final')
    judge_runs.add_argument('--lock', type=Path, help='candidate-lock.json to bind case-results.json to')
    judge_runs.add_argument('--skill-sha256', help='expected skill tree digest (required with --lock)')
    judge_runs.add_argument('--evidence-url', help='honua-io Actions run URL for this evaluation (required with --lock)')
    judge_runs.set_defaults(action=report)
    arguments = parser.parse_args(argv)
    return arguments.action(arguments)


if __name__ == '__main__':
    sys.exit(main())
