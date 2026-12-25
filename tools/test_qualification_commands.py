"""Both qualification tools as their workflows call them: each step's own script, with the variables the step sets."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

import pytest
import yaml

import candidate_lock_fake as candidate_lock
import emit_live_promise_receipts as emitter
import run_launch_stack_qualification as launch_stack
import run_runs_itself_qualification as runs_itself
import test_run_launch_stack_qualification as launch
import test_run_runs_itself_qualification as gate
from test_run_runs_itself_qualification import traceable_inbox  # noqa: F401 - a fixture

WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'
# Runs a step's script, but only notes the arguments of its Python command.
NOTE_ARGUMENTS = 'python3() { shift; printf "%s\\n" "$@" > "$RUNNER_TEMP/arguments"; }\n'


def arguments_of(step: dict, values: dict[str, str]) -> list[str]:
    """What the step's script passes to the tool when its expressions have these values, by variable name."""
    variables = {name: values.get(name, '') if '${{' in str(value) else str(value) for name, value in step['env'].items()}
    subprocess.run(['bash', '-c', NOTE_ARGUMENTS + step['run']], env={**os.environ, **variables}, check=True)
    return Path(os.environ['RUNNER_TEMP'], 'arguments').read_text().splitlines()


def steps_that_call(workflow: str, script: str) -> list[dict]:
    jobs = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding='utf-8'))['jobs']
    return [step for step in jobs['produce']['steps'] if re.search(rf'python3 tools/{script}', step.get('run', ''))]


@pytest.fixture
def runner(tmp_path, monkeypatch):
    for name, value in {'RUNNER_TEMP': str(tmp_path), 'GITHUB_RUN_ID': '42', 'GITHUB_RUN_ATTEMPT': '1',
                        'GITHUB_STEP_SUMMARY': str(tmp_path / 'step-summary.md')}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def accepted(kind: str, digest: str, lock_digest: str) -> bool:
    return emitter.main([kind, '--proof-dir', 'proof', '--server-sha', launch.SHA, '--server-digest', digest,
                         '--lock-digest', lock_digest, '--out', 'receipts']) == 0


def test_the_launch_stack_workflow_s_commands_end_in_an_accepted_proof(runner, monkeypatch):
    aws, ticks = launch.FakeQualificationAws(), iter([100.0, 970.0])
    template_sha256 = candidate_lock.write_package(runner / 'qualification-package', aws.data['get-template']['TemplateBody'])
    lock_digest = candidate_lock.write_lock(runner / 'proof', template_sha256)
    values = {'SERVER_SHA': launch.SHA, 'SERVER_DIGEST': launch.INDEX_DIGEST, 'LOCK_DIGEST': lock_digest,
              'STACK_NAME': launch.STACK, 'INSTALLER_SHA': candidate_lock.INSTALLER_SHA, 'KEEP_STACK': 'false'}
    monkeypatch.setenv('HONUA_GATE_TEMPLATE_URL', launch.TEMPLATE_URL)
    monkeypatch.setenv('HONUA_GATE_CFN_ROLE_ARN', launch.CFN_ROLE_ARN)
    monkeypatch.setattr(launch_stack, 'AwsCliAdapter', lambda _config: aws)
    monkeypatch.setattr(launch_stack, 'inspect_ghcr_image', lambda _config: launch._measurement())
    monkeypatch.setattr(launch_stack, 'observe_hardened_https', lambda _transport, _origin: {'responses': []})
    monkeypatch.setattr(launch_stack, 'time', SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _seconds: None))

    steps = steps_that_call('produce-launch-stack-proof.yml', 'run_launch_stack_qualification.py')
    assert [launch_stack.main(arguments_of(step, values)) for step in steps] == [0, 0]
    assert accepted('launch-stack', launch.INDEX_DIGEST, lock_digest)


def test_the_runs_itself_workflow_s_commands_end_in_an_accepted_proof(runner, monkeypatch, traceable_inbox):  # noqa: F811
    aws, tap = gate.FakeRunsItselfAws(), gate.FakeTap()
    deployed = aws('cloudformation', 'get-template', '--stack-name', gate.STACK)['TemplateBody']
    lock_digest = candidate_lock.write_lock(
        runner / 'proof', candidate_lock.write_package(runner / 'qualification-package', deployed))
    (runner / 'install').mkdir()
    (runner / 'install/stacks.json').write_text(json.dumps({
        'runId': gate.RUN, 'primary': gate.STACK, 'budget': gate.BUDGET_STACK, 'tapQueueUrl': gate.TAP_URL}))
    (runner / 'harness/aws/scripts').mkdir(parents=True)
    (runner / 'harness/aws/scripts/gate').touch()
    values = {'SERVER_SHA': gate.SHA, 'SERVER_DIGEST': gate.DIGEST, 'LOCK_DIGEST': lock_digest,
              'HARNESS_SHA': gate.HARNESS, 'RELEASE_TIER': 'rc'}
    row_runner, invoked = gate._fake_gate_runner(tap=tap)
    with_fakes = gate._deps(aws, row_runner, tap)
    monkeypatch.setattr(runs_itself, 'make_aws_client', lambda _region: aws)
    monkeypatch.setattr(runs_itself, 'RunsItselfDeps', lambda **_real: with_fakes)

    steps = steps_that_call('produce-runs-itself-proof.yml', 'run_runs_itself_qualification.py')
    assert [runs_itself.main(arguments_of(step, values)) for step in steps] == [0, 0]
    assert [row for row, _ in invoked] == list(runs_itself.REQUIRED_ROWS)
    assert accepted('runs-itself', gate.DIGEST, lock_digest)
    assert '**PASS**' in (runner / 'step-summary.md').read_text()
