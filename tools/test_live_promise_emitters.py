"""Fail-closed tests for live promise receipt emitters and evidence retrieval."""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest

import candidate_lock_fake as candidate_lock
import emit_live_promise_receipts as emitter
import fetch_verified_evidence as fetcher
import workflow_artifacts as artifacts

ROOT = Path(__file__).resolve().parents[1]
SHA = 'a' * 40
DIGEST = 'sha256:' + 'b' * 64
LOCK = candidate_lock.LOCK_DIGEST
NOW = dt.datetime(2026, 11, 24, 18, 0, tzinfo=dt.timezone.utc)
OBSERVED_AT = '2026-11-24T17:00:00Z'
NEW_EVIDENCE_WORKFLOWS = (
    'gate-launch-stack.yml',
    'gate-runs-itself.yml',
    'gate-whitehat.yml',
    'gate-rc2-aot-regression.yml',
    'gate-rc2-upgrade-recovery.yml',
    'gate-rc2-client-proxy.yml',
    'gate-rc2-tenant-security.yml',
    'gate-rc2-aot-soak.yml',
)
UNBUILT_WHITEHAT_PRODUCER = 'produce-whitehat-proof.yml'
PROOF_PRODUCERS = {
    'gate-launch-stack.yml': 'produce-launch-stack-proof.yml',
    'gate-runs-itself.yml': 'produce-runs-itself-proof.yml',
    'gate-whitehat.yml': UNBUILT_WHITEHAT_PRODUCER,
    'gate-rc2-upgrade-recovery.yml': 'rc2-rigor-live-probes.yml',
    'gate-rc2-client-proxy.yml': 'rc2-rigor-live-probes.yml',
    'gate-rc2-tenant-security.yml': 'rc2-rigor-live-probes.yml',
}
LAUNCH_STACK_FACTS = {
    'stackName': 'honua-gate-rc2', 'orchestrator': 'ecs', 'redis': False,
    'defaultImage': 'postgis-only', 'protectionProfile': 'Hardened',
    'publishedAotImage': True, 'imageSizeBytes': 250_000_000, 'installConsoleMinutes': 14.5,
    **candidate_lock.LAUNCH_STACK_INSTALL,
}
RUNS_ITSELF_FACTS = {
    'stackName': 'honua-gate-rc2', 'unattendedPersonMinutes': 0, 'freshInstall': True, 'watchdogMode': 'Act',
    'releaseTier': 'rc', 'notificationTapConfirmed': True, 'emailSubscriptionConfirmed': False,
    'rows': {row_id: {'status': 'PASS', 'recoveryMinutes': 2.0} for row_id in emitter.OPERATES_IDS},
    **candidate_lock.RUNS_ITSELF_INSTALL,
}


def _fresh_observed() -> str:
    stamp = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(minutes=5)
    return stamp.isoformat().replace('+00:00', 'Z')


def _identity(observed_at: str | None = None) -> dict:
    return {
        'serverSha': SHA,
        'imageDigest': DIGEST,
        'platformLockDigest': LOCK,
        'observedAt': observed_at or _fresh_observed(),
    }


def test_emit_launch_stack(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pdir = Path('proof')
    candidate_lock.write_lock(pdir)
    (pdir / 'launch-stack-proof.json').write_text(json.dumps({
        **_identity(),
        **LAUNCH_STACK_FACTS,
    }))
    assert emitter.main([
        'launch-stack', '--proof-dir', 'proof', '--server-sha', SHA,
        '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'out-ls',
    ]) == 0
    assert (tmp_path / 'out-ls/cloud-launch-stack.json').is_file()
    notes = (tmp_path / 'out-ls/release-notes.md').read_text()
    assert '<!-- honua-outcome:install-console --> 14.5 minutes' in notes


def test_emit_runs_itself(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pdir = Path('proof')
    candidate_lock.write_lock(pdir)
    (pdir / 'runs-itself-proof.json').write_text(json.dumps({
        **_identity(),
        **RUNS_ITSELF_FACTS,
    }))
    assert emitter.main([
        'runs-itself', '--proof-dir', 'proof', '--server-sha', SHA,
        '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'out-ri',
    ]) == 0
    assert (tmp_path / 'out-ri/operates-12-notify.json').is_file()
    notes = (tmp_path / 'out-ri/release-notes.md').read_text()
    assert '<!-- honua-outcome:unattended-person --> 0 minutes' in notes


@pytest.mark.parametrize('change', [
    {'harnessSha': 'trunk'}, {'freshInstall': False}, {'watchdogMode': 'NotifyOnly'},
    {'notificationTapConfirmed': False}, {'releaseTier': 'beta'}, {'releaseTier': 'ga'},
])
def test_emit_runs_itself_refuses_unpinned_shared_or_unconfirmed_installs(tmp_path, monkeypatch, change):
    monkeypatch.chdir(tmp_path)
    candidate_lock.write_lock(Path('proof'))
    Path('proof/runs-itself-proof.json').write_text(json.dumps({
        **_identity(), **RUNS_ITSELF_FACTS, **change,
    }))
    with pytest.raises(SystemExit) as exc:
        emitter.main([
            'runs-itself', '--proof-dir', 'proof', '--server-sha', SHA,
            '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'out-ri',
        ])
    assert exc.value.code not in (0, None)


@pytest.mark.parametrize('kind,install', [
    ('launch-stack', candidate_lock.LAUNCH_STACK_INSTALL), ('runs-itself', candidate_lock.RUNS_ITSELF_INSTALL),
])
@pytest.mark.parametrize('case', ['commit', 'template', 'unrecorded', 'no lock', 'another lock', 'unpublished'])
def test_a_proof_from_another_installer_package_is_refused(tmp_path, monkeypatch, capsys, kind, install, case):
    monkeypatch.chdir(tmp_path)
    digest = candidate_lock.write_lock(Path('proof'), 'pending' if case == 'unpublished' else candidate_lock.TEMPLATE_SHA256)
    commit_field = next(iter(install))
    installed = {'commit': {**install, commit_field: 'e' * 40},
                 'template': {**install, 'qualificationTemplateSha256': 'sha256:' + 'e' * 64},
                 'unpublished': {**install, 'qualificationTemplateSha256': 'pending'},
                 'unrecorded': {}}.get(case, install)
    if case == 'no lock':
        Path('proof/platform-lock.json').unlink()
    if case == 'another lock':
        Path('proof/platform-lock.json').write_bytes(candidate_lock.lock_bytes() + b' ')
    facts = {'launch-stack': LAUNCH_STACK_FACTS, 'runs-itself': RUNS_ITSELF_FACTS}[kind]
    Path(f'proof/{kind}-proof.json').write_text(json.dumps(
        {**{key: value for key, value in facts.items() if key not in install}, **_identity(),
         'platformLockDigest': digest, **installed}))
    with pytest.raises(SystemExit):
        emitter.main([kind, '--proof-dir', 'proof', '--server-sha', SHA, '--server-digest', DIGEST,
                      '--lock-digest', digest, '--out', 'out'])
    assert re.search('installer package|candidate lock|platform-lock.json', capsys.readouterr().err)


@pytest.mark.parametrize('kind,facts', [('launch-stack', LAUNCH_STACK_FACTS), ('runs-itself', RUNS_ITSELF_FACTS)])
def test_a_proof_without_an_installer_does_not_match_a_lock_without_one(tmp_path, monkeypatch, capsys, kind, facts):
    monkeypatch.chdir(tmp_path)
    Path('proof').mkdir()
    Path('proof/platform-lock.json').write_text('{}')
    digest = 'sha256:' + hashlib.sha256(b'{}').hexdigest()
    install = {**candidate_lock.LAUNCH_STACK_INSTALL, **candidate_lock.RUNS_ITSELF_INSTALL}
    Path(f'proof/{kind}-proof.json').write_text(json.dumps(
        {**{key: value for key, value in facts.items() if key not in install}, **_identity(),
         'platformLockDigest': digest}))
    with pytest.raises(SystemExit):
        emitter.main([kind, '--proof-dir', 'proof', '--server-sha', SHA, '--server-digest', DIGEST,
                      '--lock-digest', digest, '--out', 'out'])
    assert 'pins no installer commit' in capsys.readouterr().err


def test_emit_whitehat(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pdir = Path('proof')
    candidate_lock.write_lock(pdir)
    r1, r2 = b'Fable sanitized report\n', b'Astra sanitized report\n'
    (pdir / 'fable-review.md').write_bytes(r1)
    (pdir / 'astra-review.md').write_bytes(r2)
    (pdir / 'whitehat-proof.json').write_text(json.dumps({
        **_identity(),
        'stackName': 'honua-gate-whitehat-rc2',
        'stackId': 'arn:aws:cloudformation:us-east-1:123456789012:stack/honua-gate-whitehat-rc2/1',
        'openNewHighFindings': 0, 'openNewCriticalFindings': 0,
        'reviews': [
            {'model': 'claude-fable-5-2', 'reviewer': 'fable', 'source': True, 'live': True,
             'status': 'PASS', 'report': 'fable-review.md', 'reportSha256': hashlib.sha256(r1).hexdigest()},
            {'model': 'gpt-6-astra', 'reviewer': 'astra', 'source': True, 'live': True,
             'status': 'PASS', 'report': 'astra-review.md', 'reportSha256': hashlib.sha256(r2).hexdigest()},
        ],
    }))
    assert emitter.main([
        'whitehat', '--proof-dir', 'proof', '--server-sha', SHA,
        '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'out-wh',
    ]) == 0
    assert (tmp_path / 'out-wh/security-whitehat.json').is_file()
    assert (tmp_path / 'out-wh/fable-review.md').read_bytes() == r1


def test_emit_rejects_traversal_oversized_stale_and_wrong_sha(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pdir = Path('proof')
    candidate_lock.write_lock(pdir)
    base = {
        **_identity(),
        **LAUNCH_STACK_FACTS,
    }
    for bad in (
        {'imageSizeBytes': 999_000_000},
        {'observedAt': '2020-01-01T00:00:00Z'},
        {'serverSha': 'f' * 40},
    ):
        (pdir / 'launch-stack-proof.json').write_text(json.dumps({**base, **bad}))
        with pytest.raises(SystemExit) as exc:
            emitter.main([
                'launch-stack', '--proof-dir', 'proof', '--server-sha', SHA,
                '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'out-bad',
            ])
        assert exc.value.code not in (0, None)
    with pytest.raises(SystemExit) as exc:
        emitter.main([
            'launch-stack', '--proof-dir', '../proof', '--server-sha', SHA,
            '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'out-bad',
        ])
    assert exc.value.code not in (0, None)


PROOF_SOURCE = fetcher.EvidenceSource(
    'honua-io/honua-release', '123456', 'rc2-proof', 'produce-launch-stack-proof.yml')
PRODUCER_RUN = {
    'status': 'completed', 'conclusion': 'success', 'updated_at': OBSERVED_AT,
    'path': '.github/workflows/produce-launch-stack-proof.yml', 'event': 'workflow_dispatch',
    'head_repository': {'full_name': 'honua-io/honua-release'}, 'head_branch': 'trunk', 'head_sha': 'a' * 40,
}


def _fetch(source: fetcher.EvidenceSource, run: dict, comparison: object = None) -> Path:
    """Fetch evidence with GitHub answering `run` and, for the trunk comparison, `comparison`."""
    def fake_gh(cmd, capture_output=True, text=True, check=False):
        if cmd[1] == 'api':
            answer = (comparison or {'status': 'behind'}) if '/compare/refs/heads/trunk...' in cmd[2] else run
            return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), '')
        (Path(cmd[cmd.index('--dir') + 1]) / 'proof.json').write_text('{}', encoding='utf-8')
        return subprocess.CompletedProcess(cmd, 0, '', '')
    return fetcher.fetch_evidence(source, Path('evidence'), runner=fake_gh, now=NOW)


@pytest.fixture
def evidence_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path / 'evidence'


@pytest.mark.parametrize('status', ['identical', 'behind'])
def test_fetch_verified_evidence_accepts_the_producer_s_trunk_run(evidence_dir, status):
    assert (_fetch(PROOF_SOURCE, PRODUCER_RUN, {'status': status}) / 'proof.json').is_file()


@pytest.mark.parametrize('changes', [
    {'repo': 'evil/repo'}, {'run_id': 'abc'}, {'artifact': '../escape'}, {'workflow': ''},
])
def test_fetch_verified_evidence_refuses_an_invalid_source(evidence_dir, changes):
    with pytest.raises(ValueError):
        _fetch(dataclasses.replace(PROOF_SOURCE, **changes), PRODUCER_RUN)
    assert not evidence_dir.exists()


@pytest.mark.parametrize('changes', [
    {'status': 'in_progress'}, {'conclusion': 'failure'}, {'updated_at': '2020-01-01T00:00:00Z'},
    {'head_branch': 'feature/untrusted'}, {'head_branch': 'nightly-candidate-abc1234'}, {'head_branch': None},
    {'path': '.github/workflows/ci.yml'}, {'path': None},
    {'event': 'push'}, {'event': 'pull_request'}, {'event': None},
    {'head_repository': {'full_name': 'fork/honua-release'}}, {'head_repository': None}, {'head_repository': {}},
    {'head_sha': None}, {'head_sha': ''}, {'head_sha': 'trunk'},
])
def test_fetch_verified_evidence_refuses_a_run_of_anything_else(evidence_dir, changes):
    with pytest.raises(ValueError):
        _fetch(PROOF_SOURCE, {**PRODUCER_RUN, **changes})
    assert not evidence_dir.exists()


@pytest.mark.parametrize('comparison', [{'status': 'ahead'}, {'status': 'diverged'}, {'status': None}, ['behind']])
def test_fetch_verified_evidence_refuses_a_commit_outside_trunk(evidence_dir, comparison):
    with pytest.raises(ValueError, match='not built from a commit on trunk'):
        _fetch(PROOF_SOURCE, PRODUCER_RUN, comparison)
    assert not evidence_dir.exists()


@pytest.mark.parametrize('gate, producer', PROOF_PRODUCERS.items())
def test_each_proof_gate_names_its_only_producer(gate, producer):
    workflow = artifacts.load(artifacts.WORKFLOWS / gate)
    fetch, = [step['run'] for job in workflow['jobs'].values() for step in job['steps']
              if 'fetch_verified_evidence.py' in step.get('run', '')]
    assert f'--repo honua-io/honua-release \\\n  --workflow {producer} \\\n' in fetch
    assert all('source_repo' not in (trigger or {}).get('inputs', {})
               for trigger in artifacts.triggers(workflow).values())


@pytest.mark.parametrize('producer', sorted(set(PROOF_PRODUCERS.values()) - {UNBUILT_WHITEHAT_PRODUCER}))
def test_each_named_producer_runs_the_way_the_fetch_requires(producer):
    events = set(artifacts.triggers(artifacts.load(artifacts.WORKFLOWS / producer))) - {'workflow_call'}
    assert events == {fetcher.PRODUCER_EVENT}


def test_no_workflow_publishes_whitehat_proof_yet():
    assert not (artifacts.WORKFLOWS / UNBUILT_WHITEHAT_PRODUCER).exists()


def test_fetch_verified_evidence_rejects_symlinks_and_empty_dirs(tmp_path):
    empty = tmp_path / 'empty'
    empty.mkdir()
    with pytest.raises(ValueError):
        fetcher.verify_downloaded_tree(empty)

    sym_dir = tmp_path / 'sym'
    sym_dir.mkdir()
    target = tmp_path / 'outside.json'
    target.write_text('{}', encoding='utf-8')
    (sym_dir / 'link.json').symlink_to(target)
    with pytest.raises(ValueError):
        fetcher.verify_downloaded_tree(sym_dir)


def test_new_gate_workflows_fetch_authenticated_evidence_and_run_stdlib_only():
    for name in NEW_EVIDENCE_WORKFLOWS:
        text = (ROOT / '.github/workflows' / name).read_text(encoding='utf-8')
        assert 'actions: read' in text, name
        assert 'tools/fetch_verified_evidence.py' in text, name
        assert '--out evidence' in text, name

    check = subprocess.run(
        [sys.executable, '-S', '-c',
         "import sys; sys.path.insert(0, 'tools'); "
         "import fetch_verified_evidence, rc2_rigor, emit_live_promise_receipts"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert check.returncode == 0, check.stderr


def test_a_ga_cut_refuses_an_rc_runs_itself_proof(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    candidate_lock.write_lock(Path('proof'))
    Path('proof/runs-itself-proof.json').write_text(json.dumps({
        **_identity(), **RUNS_ITSELF_FACTS,
    }))
    argv = ['runs-itself', '--proof-dir', 'proof', '--server-sha', SHA,
            '--server-digest', DIGEST, '--lock-digest', LOCK, '--out', 'out']
    with pytest.raises(SystemExit) as exc:
        emitter.main([*argv, '--required-tier', 'ga'])
    assert exc.value.code not in (0, None)
    assert emitter.main(argv) == 0
