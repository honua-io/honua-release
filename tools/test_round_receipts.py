from __future__ import annotations

import hashlib

import datetime as dt
import json

import pytest

import release_promise_v2 as promise
import round_receipts as rounds
from test_release_promise_v2 import ADMISSION, CANDIDATE, LOCK_BYTES, OBSERVED, built_row, run

INSTALL = {'imageDigest': OBSERVED['serverDigest'], 'stackUrl': 'https://d111.cloudfront.example',
           'observedAt': '2026-12-10T10:00:00Z'}


def admitted(row_id: str, document: dict) -> dict:
    row = built_row(row_id)
    workflow = row['producer']['workflows'][0]
    document = {**document, 'observedAt': '2026-12-10T10:30:00Z'}
    return promise.evaluate_row(row, {workflow: [run(row_id, workflow, receipt=document)]}, ADMISSION)


@pytest.mark.parametrize('row_id,checks', [
    ('install', (7, 0)), ('journey-installed', (15, 0)), ('clients-through-waf', (7, 0)), ('runs-itself', (10, 0)),
])
def test_a_passing_row_receipt_is_admitted_for_its_candidate(row_id, checks):
    document = rounds.receipt(row_id, LOCK_BYTES, rounds.Measured(OBSERVED, checks))
    assert document['candidateId'] == CANDIDATE.id and document['status'] == 'pass'
    assert set(document['observed']) == set(built_row(row_id)['observes'])
    assert admitted(row_id, document)['status'] == 'PASS'


def test_a_row_with_a_failed_check_is_refused():
    document = rounds.receipt('clients-through-waf', LOCK_BYTES, rounds.Measured(OBSERVED, (7, 1)))
    assert document['status'] == 'fail'
    assert admitted('clients-through-waf', document)['status'] != 'PASS'


def test_an_install_with_no_facts_fails_every_check():
    assert rounds.install_checks(None, lambda: True) == (7, 7)
    assert rounds.install_checks(INSTALL, lambda: False) == (7, 1)
    assert rounds.install_checks(INSTALL, lambda: True) == (7, 0)


def test_health_is_probed_ten_minutes_after_ready():
    ready = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=4)
    slept, probed = [], []
    install = {**INSTALL, 'observedAt': ready.strftime('%Y-%m-%dT%H:%M:%SZ')}
    assert rounds.settled_health(install, lambda url: probed.append(url) or 200, slept.append)
    assert 355 <= slept[0] <= 361
    assert probed == ['https://d111.cloudfront.example/healthz/ready']


@pytest.mark.parametrize('result,checks', [
    (None, (1, 1)),
    ({'executed': False, 'expectedCheckCount': 15}, (1, 1)),
    ({'executed': True, 'passed': True, 'expectedCheckCount': 3, 'checks': ['a', 'b', 'c']}, (3, 0)),
    ({'executed': True, 'passed': False, 'expectedCheckCount': 3, 'checks': ['a']}, (3, 2)),
    ({'executed': True, 'passed': True, 'expectedCheckCount': 3, 'checks': ['a', 'a']}, (3, 2)),
])
def test_journey_checks_come_from_the_console_journey_receipt(result, checks):
    assert rounds.journey_checks(result) == checks


@pytest.mark.parametrize('result,checks', [
    (None, (1, 1)), ({'checks': {'total': 0, 'failed': 0}}, (1, 1)), ({'checks': {'total': 2, 'failed': 3}}, (1, 1)),
    ({'checks': {'total': 7, 'failed': 2}}, (7, 2)),
])
def test_counted_checks_never_pass_an_empty_or_inconsistent_result(result, checks):
    assert rounds.counted_checks(result) == checks


def test_runs_itself_counts_one_check_per_fault_row():
    rows = {row: {'status': 'PASS'} for row in rounds.RUNS_ITSELF_ROWS}
    assert rounds.runs_itself_checks({'rows': rows}) == (10, 0)
    rows['operates-3'] = {'status': 'FAIL'}
    assert rounds.runs_itself_checks({'rows': rows}) == (10, 1)
    assert rounds.runs_itself_checks(None) == (10, 10)


PACKAGE_YAML = b'Resources:\n  A:\n    Type: x\n'
PACKAGE_JSON = b'{\n  "Resources": {"A": {"Type": "x"}},\n  "\xc3\xa9": 1\n}\n'
CONSOLE_HEX = '5' * 64


def _package(tmp_path, template: bytes, digests: dict | None = None) -> rounds.InstalledFrom:
    (tmp_path / 'deploy.yaml').write_bytes(template)
    manifest = {'version': 'rc', 'sha256': {'console.zip': CONSOLE_HEX} if digests is None else digests}
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    return rounds.InstalledFrom(tmp_path, '4' * 40)


def test_deployed_template_hash_is_the_body_or_its_canonical_json():
    assert rounds.deployed_template_sha256({'TemplateBody': 'deployed'}) == \
        'sha256:' + hashlib.sha256(b'deployed').hexdigest()
    canonical = b'{"Resources":{"A":{"Type":"x"}},"\xc3\xa9":1}'
    assert rounds.deployed_template_sha256({'TemplateBody': {'\u00e9': 1, 'Resources': {'A': {'Type': 'x'}}}}) == \
        'sha256:' + hashlib.sha256(canonical).hexdigest()
    with pytest.raises(ValueError):
        rounds.deployed_template_sha256({})


def test_observed_identities_are_the_package_the_stack_was_created_from(tmp_path):
    observed = rounds.observed_identities(INSTALL, {'TemplateBody': PACKAGE_YAML.decode()}, _package(tmp_path, PACKAGE_YAML))
    assert observed == {'serverDigest': INSTALL['imageDigest'], 'installerSha': '4' * 40,
                        'templateSha256': 'sha256:' + hashlib.sha256(PACKAGE_YAML).hexdigest(),
                        'consoleBundleSha256': 'sha256:' + CONSOLE_HEX}


def test_a_json_body_matches_the_package_file_parsed_and_keeps_the_package_hash(tmp_path):
    body = {'TemplateBody': {'\u00e9': 1, 'Resources': {'A': {'Type': 'x'}}}}
    observed = rounds.observed_identities(INSTALL, body, _package(tmp_path, PACKAGE_JSON))
    assert observed['templateSha256'] == 'sha256:' + hashlib.sha256(PACKAGE_JSON).hexdigest()
    with pytest.raises(ValueError, match='not created from the candidate installer package'):
        rounds.observed_identities(INSTALL, {'TemplateBody': {'Resources': {}}}, _package(tmp_path, PACKAGE_JSON))
    with pytest.raises(ValueError, match='not created from the candidate installer package'):
        rounds.observed_identities(INSTALL, body, _package(tmp_path, PACKAGE_YAML))


@pytest.mark.parametrize('body', [PACKAGE_YAML.decode() + ' ', 'Resources: {}\n'])
def test_a_string_body_must_be_byte_equal_to_the_package_template(tmp_path, body):
    with pytest.raises(ValueError, match='not created from the candidate installer package'):
        rounds.observed_identities(INSTALL, {'TemplateBody': body}, _package(tmp_path, PACKAGE_YAML))


def test_no_body_or_no_packaged_console_is_refused(tmp_path):
    with pytest.raises(ValueError, match='no original template body'):
        rounds.observed_identities(INSTALL, {}, _package(tmp_path, PACKAGE_YAML))
    with pytest.raises(ValueError, match='console.zip'):
        rounds.observed_identities(INSTALL, {'TemplateBody': PACKAGE_YAML.decode()},
                                   _package(tmp_path, PACKAGE_YAML, {'deploy.yaml': '6' * 64}))


def test_observed_command_writes_the_package_identities_or_fails_closed(tmp_path, capsys):
    source = _package(tmp_path, PACKAGE_YAML)
    (tmp_path / 'install.json').write_text(json.dumps(INSTALL))
    (tmp_path / 'deployed.json').write_text(json.dumps({'TemplateBody': PACKAGE_YAML.decode()}))
    argv = ['observed', '--install', str(tmp_path / 'install.json'), '--deployed-template', str(tmp_path / 'deployed.json'),
            '--package', str(source.package), '--installer-sha', '4' * 40, '--out', str(tmp_path / 'observed.json')]
    assert rounds.main(argv) == 0
    assert json.loads((tmp_path / 'observed.json').read_text())['consoleBundleSha256'] == 'sha256:' + CONSOLE_HEX
    (tmp_path / 'deployed.json').write_text(json.dumps({'TemplateBody': 'Resources: {}\n'}))
    assert rounds.main(argv) == 1
    assert '::error::round receipts observed' in capsys.readouterr().err


def test_runs_itself_reports_only_what_its_own_proof_recorded():
    proof = {'imageDigest': 'sha256:' + '1' * 64, 'harnessSha': '4' * 40}
    assert rounds.runs_itself_observed(proof) == {'serverDigest': proof['imageDigest'], 'installerSha': '4' * 40}
    assert rounds.runs_itself_observed(None) == {}


def test_the_lock_must_regenerate_to_the_dispatched_candidate(tmp_path):
    lock = tmp_path / 'platform-lock.json'
    lock.write_bytes(LOCK_BYTES)
    assert rounds.regenerate_lock(tmp_path / 'platform-manifest.yaml', CANDIDATE.id, lock)['installer_sha'] == '4' * 40
    with pytest.raises(ValueError, match='does not regenerate'):
        rounds.regenerate_lock(tmp_path / 'platform-manifest.yaml', 'sha256:' + '0' * 64, lock)


def test_row_command_writes_a_failed_receipt_when_the_result_is_missing(tmp_path):
    (tmp_path / 'lock.json').write_bytes(LOCK_BYTES)
    (tmp_path / 'observed.json').write_text(json.dumps(OBSERVED))
    assert rounds.main(['row', 'clients-through-waf', '--result', str(tmp_path / 'absent.json'),
                        '--lock', str(tmp_path / 'lock.json'), '--observed', str(tmp_path / 'observed.json'),
                        '--out', str(tmp_path / 'receipts')]) == 0
    written = json.loads((tmp_path / 'receipts/clients-through-waf.json').read_text())
    assert written['status'] == 'fail' and written['checks'] == {'total': 1, 'failed': 1}


def test_a_runs_itself_proof_without_its_template_identity_is_not_admitted():
    observed = rounds.runs_itself_observed({'imageDigest': OBSERVED['serverDigest'], 'harnessSha': OBSERVED['installerSha']})
    document = rounds.receipt('runs-itself', LOCK_BYTES, rounds.Measured(observed, (10, 0)))
    assert admitted('runs-itself', document)['status'] != 'PASS'


def test_the_lock_is_regenerated_into_a_directory_that_does_not_exist_yet(tmp_path, monkeypatch):
    lock = tmp_path / 'lock' / 'platform-lock.json'
    monkeypatch.setattr(rounds, 'ensure_lock', lambda out, manifest: out.write_bytes(LOCK_BYTES))
    assert rounds.regenerate_lock(tmp_path / 'platform-manifest.yaml', CANDIDATE.id, lock)['candidate_id'] == CANDIDATE.id


def test_a_json_body_with_other_value_types_is_not_the_package_template():
    package = json.dumps({'Resources': {'A': {'Enabled': True, 'Count': 1}}}).encode()
    with pytest.raises(ValueError):
        rounds.packaged_template_sha256({'TemplateBody': {'Resources': {'A': {'Enabled': 1, 'Count': 1.0}}}}, package)
