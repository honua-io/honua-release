"""The release-train verdict passes only when every signal, every surface and the image have passing evidence."""
from __future__ import annotations

import copy
import json

import pytest

import release_train_validation as train

DIGEST = 'sha256:' + '1' * 64


def signal(name: str, repository: str | None = None) -> dict:
    return {'id': name, 'owningRepo': repository, 'evidenceState': 'passed', 'waiver': None, 'blockers': []}


MANIFEST = {
    'releaseId': 'honua-2026-12-rc', 'channel': 'rc', 'observedAt': '2026-12-21T00:00:00Z',
    'candidate': {'ref': 'a' * 40, 'image': {'repository': 'ghcr.io/honua-io/honua-server', 'tag': 'rc-1',
                                             'digest': DIGEST, 'evidenceState': 'passed', 'blockers': []}},
    'releaseGates': [signal('server-cite', 'honua-io/honua-server')],
    'repositoryLanes': [signal('sdk-js', 'honua-io/honua-sdk-js'), signal('console', 'honua-io/honua-console'),
                        signal('iac', 'honua-io/honua-iac')],
    'releaseLaneCriteria': [signal('image-compatibility')],
}


def test_a_manifest_with_passing_evidence_everywhere_passes():
    bundle = train.validate(MANIFEST)
    assert bundle['verdict'] == train.PASS and {check['status'] for check in bundle['checks']} == {'passed'}


SPOILERS = {
    'a blocked gate': lambda m: m['releaseGates'][0].update(evidenceState='blocked'),
    'a gate with no state': lambda m: m['releaseGates'][0].pop('evidenceState'),
    'a passed gate that still has a blocker': lambda m: m['releaseGates'][0].update(blockers=[{'reason': 'open'}]),
    'a waived gate': lambda m: m['releaseGates'][0].update(evidenceState='blocked', waiver={'approvedBy': 'x'}),
    'a blocked lane beside a passing one': lambda m: m['repositoryLanes'].append(
        signal('sdk-python', 'honua-io/honua-sdk-python') | {'evidenceState': 'blocked'}),
    'a blocked criterion': lambda m: m['releaseLaneCriteria'][0].update(evidenceState='missing'),
    'no gates': lambda m: m.update(releaseGates=[]),
    'no criteria': lambda m: m.pop('releaseLaneCriteria'),
    'no SDK signal': lambda m: m['repositoryLanes'].pop(0),
    'no Console signal': lambda m: m['repositoryLanes'].pop(1),
    'no Terraform signal': lambda m: m['repositoryLanes'].pop(2),
    'an unknown repository claims the SDK': lambda m: m['repositoryLanes'][0].update(owningRepo='honua-io/honua-sdk-fake'),
    'no candidate': lambda m: m.pop('candidate'),
    'no image': lambda m: m['candidate'].pop('image'),
    'no digest': lambda m: m['candidate']['image'].update(digest=None),
    'a tag for a digest': lambda m: m['candidate']['image'].update(digest='latest'),
    'an unpublished image': lambda m: m['candidate']['image'].update(evidenceState='blocked'),
    'no commit': lambda m: m['candidate'].update(ref=None),
}


@pytest.mark.parametrize('spoil', SPOILERS.values(), ids=SPOILERS.keys())
def test_missing_or_blocked_evidence_fails(spoil):
    manifest = copy.deepcopy(MANIFEST)
    spoil(manifest)
    bundle = train.validate(manifest)
    assert bundle['verdict'] == train.FAIL
    assert all(check['reasons'] for check in bundle['checks'] if check['status'] == 'blocked')


def test_the_command_writes_the_verdict_and_fails_only_without_one(tmp_path, capsys):
    source, out = tmp_path / 'manifest.json', tmp_path / 'bundle.json'
    arguments = ['--manifest', str(source), '--out', str(out)]
    for content in ('', '[]', 'null', '{"releaseGates": ["passed"]}'):
        source.write_text(content)
        assert train.main(arguments) == 1 and not out.exists()
    source.write_text('{}')
    assert train.main(arguments) == 0 and json.loads(out.read_text())['verdict'] == train.FAIL
    assert 'Verdict: **fail**' in capsys.readouterr().out
