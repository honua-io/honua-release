"""Release locks are accepted only with an attestation from the source ref their producer runs on."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'
TRUNK = 'refs/heads/trunk'
REHEARSAL = 'refs/heads/rehearsal'
REPOSITORY = 'honua-io/honua-release'
# Verifies like gh: an omitted constraint accepts any signer, a given one must match the signature.
GH = '''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
def option(name, signed):
    return args[args.index(name) + 1] if name in args else signed
if args[:2] == ['attestation', 'verify']:
    ref, workflow = os.environ['SIGNED_REF'], os.environ['SIGNED_WORKFLOW']
    assert option('--repo', None) == os.environ['GITHUB_REPOSITORY']
    print('verified', args[2])
    sys.exit(option('--source-ref', ref) != ref or not option('--signer-workflow', workflow).endswith(workflow))
'''


def _run_step(tmp_path: Path, step: tuple[str, str, str], env: dict[str, str]) -> subprocess.CompletedProcess:
    workflow, job, name = step
    steps = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding='utf-8'))['jobs'][job]['steps']
    script = next(item['run'] for item in steps if item.get('name') == name)
    script = script.replace('${{ inputs.candidate_snapshot }}', 'false')
    (tmp_path / 'tools').symlink_to(Path(__file__).resolve().parent)
    tools = tmp_path / 'bin'
    tools.mkdir()
    for command, body in {'gh': GH, 'python': '#!/bin/sh\nexit 0\n'}.items():
        (tools / command).write_text(body, encoding='utf-8')
        (tools / command).chmod(0o755)
    for directory in ('_candidate', '_retained', '_rollback-target', 'out/rollback-certification'):
        (tmp_path / directory).mkdir(parents=True)
    for directory in ('_retained', '_rollback-target'):
        (tmp_path / directory / 'platform-lock.json').write_text('{}', encoding='utf-8')
    return subprocess.run(
        ['bash', '-e', '-c', script], cwd=tmp_path, capture_output=True, text=True, check=False,
        env={**os.environ, 'PATH': f'{tools}:{os.environ["PATH"]}', 'GITHUB_REPOSITORY': REPOSITORY, **env})


@pytest.mark.parametrize('step', ['Resolve and verify retained lock A and frozen lock B',
                                  'Verify the retained target after retrieval'])
@pytest.mark.parametrize('run_ref,signed_ref,accepted', [
    (TRUNK, TRUNK, True), (REHEARSAL, TRUNK, True), (REHEARSAL, REHEARSAL, True),
    (TRUNK, REHEARSAL, False), (REHEARSAL, 'refs/heads/other', False),
])
def test_rollback_locks_come_from_trunk_or_the_run_that_froze_them(tmp_path, step, run_ref, signed_ref, accepted):
    completed = _run_step(tmp_path, ('rollback-certification.yml', 'certify', step), {
        'GITHUB_REF': run_ref, 'SIGNED_REF': signed_ref, 'SIGNED_WORKFLOW': 'release-train.yml',
        'CANDIDATE_SNAPSHOT': 'false', 'MANUAL_LOCK_SOURCE': ''})
    assert (completed.returncode == 0) is accepted, completed.stderr
    if accepted:
        logs = (tmp_path / 'out/rollback-certification').glob('*-lock-verification.log')
        assert ['verified' in log.read_text(encoding='utf-8') for log in logs] == [True]


@pytest.mark.parametrize('signed_ref,signed_workflow,accepted', [
    (TRUNK, '/.github/workflows/gp-release-process.yml', True),
    (REHEARSAL, '/.github/workflows/gp-release-process.yml', False),
    (TRUNK, '/.github/workflows/release-train.yml', False),
])
def test_a_promoted_process_lock_comes_from_the_trunk_release_workflow(
        tmp_path, signed_ref, signed_workflow, accepted):
    completed = _run_step(
        tmp_path, ('gp-promote-process.yml', 'promote', 'Fetch and verify the attested release lock'), {
            'SIGNED_REF': signed_ref, 'SIGNED_WORKFLOW': signed_workflow, 'RELEASE_RUN_ID': '1',
            'ARTIFACT_NAME': 'gp-process-release', 'EXPECTED_DIGEST': 'sha256:expected',
            'BASH_ENV': str(_python3_function(tmp_path))})
    assert (completed.returncode == 0) is accepted, completed.stderr


def _python3_function(tmp_path: Path) -> Path:
    """Stands in for the lock tools in the step's shell, leaving the interpreter `gh` runs on alone."""
    script = tmp_path / 'python3.sh'
    script.write_text('python3() { echo sha256:expected; }\n', encoding='utf-8')
    return script
