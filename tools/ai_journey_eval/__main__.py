"""Run an AI-journey evaluation, or judge finished runs.

  PYTHONPATH=tools python3 -m ai_journey_eval run --template TEMPLATE --skill SKILL_DIR --output artifacts/NAME
  PYTHONPATH=tools python3 -m ai_journey_eval report artifacts/NAME [artifacts/OTHER ...]
  PYTHONPATH=tools python3 -m ai_journey_eval rescore artifacts/NAME --template TEMPLATE --output artifacts/NEW
"""
from __future__ import annotations

import argparse
import hashlib
from itertools import product
import json
from pathlib import Path
import shutil
import subprocess
import sys

from ai_journey_eval.agents import AGENTS
from ai_journey_eval.campaign import Campaign, host_paths_to_hide, plan_trials, run_trials, tree_digest
from ai_journey_eval.install_parameters import InstallParameters
from ai_journey_eval.journey import ARMS, WITH_SKILL, load_task_set
from ai_journey_eval.pass_rule import PASS, judge, trial_key
from ai_journey_eval.rescore import rescore_trial
from ai_journey_eval.sandbox import require_maskable

INSTALL_TASKS = Path(__file__).parent / 'tasks/install-parameters.yaml'
CAMPAIGN_SCHEMA = 'honua.ai-journey-campaign/v1'
DEFAULT_RUNS = 3
SCORER_FILES = (*(Path(__file__).with_name(name) for name in (
    'install_parameters.py', 'journey.py', 'campaign.py', 'rescore.py')), Path(__file__).parents[1] / 'cfn_template.py')
SHARED_IDENTITY = ('taskSetSha256', 'templateSha256', 'scorerSha256', 'answerContract', 'models', 'cliVersions')


def _file_digest(*paths: Path) -> str:
    return 'sha256:' + hashlib.sha256(b'\0'.join(path.read_bytes() for path in paths)).hexdigest()


def _cli_version(command: str) -> str:
    return subprocess.run([command, '--version'], capture_output=True, text=True, check=True).stdout.strip()


def run(arguments: argparse.Namespace) -> int:
    task_set, part = load_task_set(arguments.tasks), InstallParameters(arguments.template)
    for task in task_set.tasks:
        part.validate(task)
    if not (arguments.skill / 'SKILL.md').is_file():
        raise SystemExit(f'{arguments.skill} holds no SKILL.md')
    runs = range(arguments.first_run, arguments.first_run + arguments.runs)
    planned = plan_trials(task_set, list(product(arguments.models, arguments.arms)), runs)
    inputs = (arguments.template, arguments.skill, arguments.output)
    hidden = (*host_paths_to_hide(), *(path.resolve() for path in inputs))
    require_maskable(hidden)
    arguments.output.mkdir(parents=True)
    skill = arguments.output / 'skill'
    shutil.copytree(arguments.skill, skill)
    campaign = Campaign(part, task_set, skill, hidden, arguments.output)
    header = {'schema': CAMPAIGN_SCHEMA, 'taskSetSha256': _file_digest(arguments.tasks),
              'templateSha256': _file_digest(arguments.template), 'scorerSha256': _file_digest(*SCORER_FILES),
              'answerContract': part.answer_contract, 'skillSha256': tree_digest(skill),
              'models': {name: AGENTS[name].model for name in arguments.models},
              'cliVersions': {'claude': _cli_version('claude'), 'codex': _cli_version('codex')},
              'planned': planned}
    (arguments.output / 'campaign.json').write_text(json.dumps(header, indent=2) + '\n', encoding='utf-8')
    run_trials(campaign, planned, arguments.workers)
    return report(argparse.Namespace(directories=[arguments.output]))


def rescore(arguments: argparse.Namespace) -> int:
    task_set, part = load_task_set(arguments.tasks), InstallParameters(arguments.template)
    for task in task_set.tasks:
        part.validate(task)
    header = json.loads((arguments.directory / 'campaign.json').read_bytes())
    if header['templateSha256'] != _file_digest(arguments.template):
        raise SystemExit('the runs used another installer template')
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
    header |= {'taskSetSha256': _file_digest(arguments.tasks), 'scorerSha256': _file_digest(*SCORER_FILES),
               'rescoredFrom': str(arguments.directory)}
    (arguments.output / 'campaign.json').write_text(json.dumps(header, indent=2) + '\n', encoding='utf-8')
    return report(argparse.Namespace(directories=[arguments.output]))


def _load_campaigns(directories: list[Path]) -> tuple[list[dict], list[dict]]:
    headers = [json.loads((directory / 'campaign.json').read_bytes()) for directory in directories]
    treated = [header for header in headers if any(trial['arm'] == WITH_SKILL for trial in header['planned'])]
    for compared, fields in ((headers, SHARED_IDENTITY), (treated, ('skillSha256',))):
        for field in fields:
            if any(header[field] != compared[0][field] for header in compared):
                raise SystemExit(f'the runs are not comparable: {field} differs')
    trials = [json.loads(path.read_bytes()) for directory in directories
              for path in sorted(directory.glob('trials/*/trial.json'))]
    return [trial for header in headers for trial in header['planned']], trials


def report(arguments: argparse.Namespace) -> int:
    result = judge(*_load_campaigns(arguments.directories))
    text = json.dumps(result, indent=2) + '\n'
    (arguments.directories[-1] / 'report.json').write_text(text, encoding='utf-8')
    print(text, end='')
    return 0 if result['verdict'] == PASS else 1


def _positive(text: str) -> int:
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)
    runner = commands.add_parser('run', help='run trials, then judge them')
    runner.add_argument('--template', type=Path, required=True, help='installer template supplied at run time')
    runner.add_argument('--skill', type=Path, required=True)
    runner.add_argument('--output', type=Path, required=True, help='new directory under artifacts/')
    runner.add_argument('--tasks', type=Path, default=INSTALL_TASKS)
    runner.add_argument('--models', nargs='+', choices=sorted(AGENTS), default=sorted(AGENTS))
    runner.add_argument('--arms', nargs='+', choices=ARMS, default=list(ARMS))
    runner.add_argument('--runs', type=_positive, default=DEFAULT_RUNS)
    runner.add_argument('--first-run', type=_positive, default=1, help='number of the first run, to extend a campaign')
    runner.add_argument('--workers', type=_positive, default=4)
    runner.set_defaults(action=run)
    scorer = commands.add_parser('rescore', help='score recorded answers again after a scoring fix, without new runs')
    scorer.add_argument('directory', type=Path)
    scorer.add_argument('--template', type=Path, required=True)
    scorer.add_argument('--tasks', type=Path, default=INSTALL_TASKS)
    scorer.add_argument('--output', type=Path, required=True)
    scorer.set_defaults(action=rescore)
    judge_runs = commands.add_parser('report', help='judge one or more finished runs of the same task set')
    judge_runs.add_argument('directories', type=Path, nargs='+')
    judge_runs.set_defaults(action=report)
    arguments = parser.parse_args(argv)
    return arguments.action(arguments)


if __name__ == '__main__':
    sys.exit(main())
