from __future__ import annotations

import hashlib

import datetime as dt
import io
import json
import os
import subprocess
import zipfile

import pytest

import promise_receipt
import release_promise_v2 as promise
import round_receipts as rounds
import workflow_artifacts as artifacts
from test_installer_package import published_template
from test_release_promise_v2 import ADMISSION, CANDIDATE, CONSOLE_SHA, LOCK, LOCK_BYTES, OBSERVED, built_row, history, run

INSTALL = {
    'serverSha': CANDIDATE.server_sha,
    'imageDigest': OBSERVED['serverDigest'],
    'platformLockDigest': CANDIDATE.id,
    'stackUrl': 'https://d111.cloudfront.example',
    'observedAt': '2026-12-10T10:00:00Z',
    'orchestrator': 'ecs',
    'redis': False,
    'defaultImage': 'postgis-only',
    'protectionProfile': 'Hardened',
    'publishedAotImage': True,
    'imageSizeBytes': 200_000_000,
    'cpuArchitecture': 'ARM64',
    'resolvedPlatformImageDigest': 'sha256:' + '7' * 64,
    'healthyTaskCount': 1,
}


def _waf_result(**changes) -> dict:
    readers = [{'id': name, 'client': name, 'userAgent': name, 'forbidden403': 0,
                'featureCount': 7, 'expectedCount': 7, 'status': 'pass', 'detail': ''}
               for name in rounds.WAF_READERS]
    base = {'schema': rounds.WAF_SCHEMA, 'stackOrigin': INSTALL['stackUrl'], 'oracle': 7,
            'checks': {'total': 7, 'failed': 0}, 'readers': readers,
            'cleanup': {'id': 'cleanup', 'status': 'pass', 'detail': 'removed'}}
    return {**base, **changes}


def _live_result(**changes) -> dict:
    base = {'schema': rounds.LIVE_ROUND_SCHEMA, 'checks': {'total': 3, 'failed': 0},
            'counts': {'passed': 3, 'failed': 0, 'skipped': 0, 'xfailed': 0, 'missing': 0},
            'notPassing': []}
    return {**base, **changes}


def _runs_itself_proof(**changes) -> dict:
    rows = {row: {'status': 'PASS'} for row in rounds.RUNS_ITSELF_ROWS}
    base = {'serverSha': CANDIDATE.server_sha, 'imageDigest': OBSERVED['serverDigest'],
            'platformLockDigest': CANDIDATE.id, 'harnessSha': OBSERVED['installerSha'],
            'qualificationTemplateSha256': OBSERVED['qualificationTemplateSha256'],
            'status': 'PASS', 'freshInstall': True, 'watchdogMode': 'Act',
            'notificationTapConfirmed': True, 'rows': rows}
    return {**base, **changes}


def admitted(row_id: str, document: dict) -> dict:
    row = built_row(row_id)
    workflow = row['producer']['workflows'][0]
    document = {**document, 'observedAt': '2026-12-10T10:30:00Z'}
    return promise.evaluate_row(row, {workflow: history(row_id, [run(row_id, workflow, receipt=document)])}, ADMISSION)


@pytest.mark.parametrize('row_id,checks', [
    ('install', (7, 0)), ('journey-installed', (16, 0)), ('clients-through-waf', (7, 0)), ('runs-itself', (10, 0)),
])
def test_a_passing_row_receipt_is_admitted_for_its_candidate(row_id, checks):
    document = promise_receipt.receipt(row_id, LOCK_BYTES, rounds.Measured(OBSERVED, checks))
    assert document['candidateId'] == CANDIDATE.id and document['status'] == 'pass'
    assert set(document['observed']) == set(built_row(row_id)['observes'])
    assert admitted(row_id, document)['status'] == 'PASS'


def test_a_row_with_a_failed_check_is_refused():
    document = promise_receipt.receipt('clients-through-waf', LOCK_BYTES, rounds.Measured(OBSERVED, (7, 1)))
    assert document['status'] == 'fail'
    assert admitted('clients-through-waf', document)['status'] != 'PASS'


def test_an_install_with_no_facts_fails_every_check():
    assert rounds.install_checks(None, lambda: True) == (7, 7)
    assert rounds.install_checks(INSTALL, lambda: False) == (7, 1)
    assert rounds.install_checks(INSTALL, lambda: True) == (7, 0)


@pytest.mark.parametrize('field,value', [
    ('redis', True),
    ('protectionProfile', 'Basic'),
    ('publishedAotImage', False),
    ('defaultImage', 'full'),
    ('imageSizeBytes', 400_000_000),
    ('healthyTaskCount', 0),
    ('orchestrator', 'lambda'),
    ('cpuArchitecture', 'SPARC'),
    ('resolvedPlatformImageDigest', 'not-a-digest'),
    ('stackUrl', 'http://insecure.example'),
])
def test_install_checks_fail_when_any_required_fact_is_invalid(field, value):
    bad = {**INSTALL, field: value}
    total, failed = rounds.install_checks(bad, lambda: True)
    assert total == 7 and failed >= 1


def test_settled_health_fails_closed_on_missing_or_bad_timestamp():
    assert rounds.settled_health({**INSTALL, 'observedAt': 'not-a-time'}, lambda url: 200) is False
    assert rounds.settled_health({**INSTALL, 'observedAt': None}, lambda url: 200) is False
    assert rounds.settled_health({**INSTALL, 'stackUrl': 'http://insecure.example'}, lambda url: 200) is False


def test_health_is_probed_ten_minutes_after_ready():
    ready = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=4)
    slept, probed = [], []
    install = {**INSTALL, 'observedAt': ready.strftime('%Y-%m-%dT%H:%M:%SZ')}
    assert rounds.settled_health(install, lambda url: probed.append(url) or 200, slept.append)
    assert 355 <= slept[0] <= 361
    assert probed == ['https://d111.cloudfront.example/healthz/ready']


JOURNEY_CHECKS = [f'step {number}' for number in range(16)]
JOURNEY = {'row': 'journey-installed', 'executed': True, 'passed': True, 'checkCount': 16, 'expectedCheckCount': 16,
           'checks': JOURNEY_CHECKS, 'consoleSha': CONSOLE_SHA}


@pytest.mark.parametrize('result,checks', [
    (None, (1, 1)),
    ({'executed': False, 'expectedCheckCount': 16}, (1, 1)),
    (JOURNEY, (16, 0)),
    ({**JOURNEY, 'checks': [*JOURNEY_CHECKS, 'one more'], 'checkCount': 17, 'expectedCheckCount': 17}, (17, 0)),
    ({**JOURNEY, 'passed': False, 'checks': ['a'], 'checkCount': 1}, (16, 15)),
    ({**JOURNEY, 'checks': ['a'] * 16}, (16, 15)),
    ({**JOURNEY, 'checks': 'abc'}, (1, 1)),
    ({**JOURNEY, 'checks': [*JOURNEY_CHECKS[1:], '']}, (16, 16)),
    ({**JOURNEY, 'row': 'other'}, (16, 1)),
    ({**JOURNEY, 'checkCount': 2}, (16, 1)),
    ({**JOURNEY, 'expectedCheckCount': True}, (1, 1)),
])
def test_journey_checks_come_from_the_console_journey_receipt(result, checks):
    assert rounds.journey_checks(result) == checks


def test_a_journey_that_expects_fewer_checks_than_the_criterion_fails():
    short = {**JOURNEY, 'checks': ['a', 'b', 'c'], 'checkCount': 3, 'expectedCheckCount': 3}
    assert rounds.journey_checks(short) == (16, 13)


@pytest.mark.parametrize('console_sha,failed', [(CONSOLE_SHA, 0), ('9' * 40, 1), (None, 1)])
def test_the_journey_receipt_names_its_console_commit_and_only_the_candidates_passes(tmp_path, console_sha, failed):
    files = {'lock': LOCK, 'observed': OBSERVED, 'result': {**JOURNEY, 'consoleSha': console_sha}}
    (tmp_path / 'lock').write_bytes(LOCK_BYTES)
    for name in ('observed', 'result'):
        (tmp_path / name).write_text(json.dumps(files[name]))
    options = [part for name in files for part in (f'--{name}', str(tmp_path / name))]
    assert rounds.main(['row', 'journey-installed', *options, '--out', str(tmp_path / 'receipts')]) == failed
    receipt = json.loads((tmp_path / 'receipts/journey-installed.json').read_text())
    assert (receipt['status'], receipt['checks']['failed'], receipt['consoleSha']) == ('fail' if failed else 'pass', failed, console_sha)


def test_the_round_runs_the_journey_of_the_candidates_console_commit():
    jobs = artifacts.load(artifacts.WORKFLOWS / 'candidate-round.yml')['jobs']
    assert jobs['candidate']['outputs']['console_sha'] == '${{ steps.lock.outputs.console_sha }}'
    assert 'candidate' in jobs['journey-installed']['needs']
    assert jobs['journey-installed']['with']['console_ref'] == '${{ needs.candidate.outputs.console_sha }}'


def test_the_journey_result_is_stamped_with_the_commit_that_was_checked_out(tmp_path):
    steps = artifacts.load(artifacts.WORKFLOWS / 'gate-journey.yml')['jobs']['installed']['steps']
    names = [step.get('name') for step in steps]
    position = names.index('Name the Console commit the journey came from')
    assert names.index('Run the installed journey as the stack\'s test operator') < position
    assert 'upload-artifact' in steps[position + 1]['uses'] and steps[position]['if'] == '${{ !cancelled() }}'
    git = ['git', '-C', str(tmp_path / 'console'), '-c', 'user.name=t', '-c', 'user.email=t@example.invalid']
    subprocess.run(['git', 'init', '-q', str(tmp_path / 'console')], check=True)
    subprocess.run([*git, 'commit', '-q', '--allow-empty', '-m', 'journey'], check=True)
    head = subprocess.run([*git, 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
    result = tmp_path / 'journey-installed.json'
    stamp = ['bash', '-c', steps[position]['run']]
    environ = {**os.environ, 'RESULT': str(result)}
    subprocess.run(stamp, cwd=tmp_path, env=environ, check=True)
    assert not result.exists()
    result.write_text(json.dumps({**JOURNEY, 'consoleSha': 'claimed'}))
    subprocess.run(stamp, cwd=tmp_path, env=environ, check=True)
    assert json.loads(result.read_text()) == {**JOURNEY, 'consoleSha': head}


def test_clients_through_waf_checks_validate_readers_oracle_and_cleanup():
    assert rounds.clients_through_waf_checks(_waf_result()) == (7, 0)
    assert rounds.clients_through_waf_checks(None) == (1, 1)
    assert rounds.clients_through_waf_checks(_waf_result(schema='wrong')) == (1, 1)
    forged_cleanup = _waf_result(cleanup={'id': 'cleanup', 'status': 'fail'})
    assert rounds.clients_through_waf_checks(forged_cleanup) == (7, 1)
    bad_reader = _waf_result()
    bad_reader['readers'][0]['forbidden403'] = 1
    assert rounds.clients_through_waf_checks(bad_reader) == (7, 1)
    missing_reader = _waf_result()
    missing_reader['readers'].pop()
    assert rounds.clients_through_waf_checks(missing_reader) == (7, 7)
    mismatch_count = _waf_result()
    mismatch_count['readers'][1]['featureCount'] = 6
    assert rounds.clients_through_waf_checks(mismatch_count) == (7, 1)


def test_live_regression_checks_validate_schema_counts_and_not_passing():
    assert rounds.live_regression_checks(_live_result()) == (3, 0)
    assert rounds.live_regression_checks(None) == (1, 1)
    assert rounds.live_regression_checks(_live_result(schema='wrong')) == (1, 1)
    forged = _live_result(counts={'passed': 2, 'failed': 1, 'skipped': 0, 'xfailed': 0, 'missing': 0},
                          notPassing=[{'case': 'a', 'outcome': 'failed'}])
    assert rounds.live_regression_checks(forged)[1] >= 1
    bad_not_passing = _live_result(checks={'total': 3, 'failed': 1},
                                   counts={'passed': 2, 'failed': 1, 'skipped': 0, 'xfailed': 0, 'missing': 0},
                                   notPassing=[])
    assert rounds.live_regression_checks(bad_not_passing) == (3, 1)
    passing_with_missing = _live_result(checks={'total': 3, 'failed': 1},
                                        counts={'passed': 2, 'failed': 0, 'skipped': 0, 'xfailed': 0, 'missing': 1},
                                        notPassing=[])
    assert rounds.live_regression_checks(passing_with_missing) == (3, 1)


@pytest.mark.parametrize('result,checks', [
    (None, (1, 1)), ({'checks': {'total': 0, 'failed': 0}}, (1, 1)), ({'checks': {'total': 2, 'failed': 3}}, (1, 1)),
    ({'checks': {'total': 7, 'failed': 2}}, (7, 2)),
])
def test_counted_checks_never_pass_an_empty_or_inconsistent_result(result, checks):
    assert rounds.counted_checks(result) == checks


def test_runs_itself_counts_one_check_per_fault_row():
    proof = _runs_itself_proof()
    assert rounds.runs_itself_checks(proof) == (10, 0)
    proof['rows']['operates-3'] = {'status': 'FAIL'}
    assert rounds.runs_itself_checks(proof) == (10, 1)
    assert rounds.runs_itself_checks(None) == (10, 10)


@pytest.mark.parametrize('change', [
    {'status': 'FAIL'},
    {'freshInstall': False},
    {'watchdogMode': 'NotifyOnly'},
    {'notificationTapConfirmed': False},
])
def test_runs_itself_checks_fail_when_proof_invariants_fail(change):
    total, failed = rounds.runs_itself_checks(_runs_itself_proof(**change))
    assert total == 10 and failed >= 1


def test_build_row_receipt_fails_on_missing_observed_or_wrong_candidate_binding():
    missing_obs = {k: v for k, v in OBSERVED.items() if k != 'consoleBundleSha256'}
    doc = rounds.build_row_receipt('install', LOCK_BYTES, (missing_obs, INSTALL, (7, 0)))
    assert doc['status'] == 'fail' and doc['checks']['failed'] == 1
    stale_install = {**INSTALL, 'platformLockDigest': 'sha256:' + 'f' * 64}
    doc = rounds.build_row_receipt('install', LOCK_BYTES, (OBSERVED, stale_install, (7, 0)))
    assert doc['status'] == 'fail' and doc['checks']['failed'] == 1
    stale_proof = _runs_itself_proof(harnessSha='0' * 40)
    doc = rounds.build_row_receipt('runs-itself', LOCK_BYTES, (OBSERVED, stale_proof, (10, 0)))
    assert doc['status'] == 'fail' and doc['checks']['failed'] == 1
    good_proof = _runs_itself_proof()
    doc = rounds.build_row_receipt('runs-itself', LOCK_BYTES, (OBSERVED, good_proof, (10, 0)))
    assert doc['status'] == 'pass' and doc['checks'] == {'total': 10, 'failed': 0}


PACKAGED_IMAGE = f"ghcr.io/honua-io/honua-server@{INSTALL['imageDigest']}"
PACKAGE_YAML = published_template(PACKAGED_IMAGE)
PACKAGE_BODY = {'Mappings': {'Published': {'Server': {'Image': PACKAGED_IMAGE}}}, 'Resources': {'A': {'Type': 'x'}}, '\u00e9': 1}
PACKAGE_JSON = json.dumps(PACKAGE_BODY, indent=2, ensure_ascii=False).encode() + b'\n'
CONSOLE_FILES = {'index.html': b'<!doctype html><base href="/console/">', 'config.json': b'{"apiBaseUrl":"/"}\n'}


def _console_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        for name, data in CONSOLE_FILES.items():
            archive.writestr(name, data)
    return buf.getvalue()


CONSOLE_ZIP = _console_zip_bytes()
CONSOLE_HEX = hashlib.sha256(CONSOLE_ZIP).hexdigest()


def _served_console(url: str, **options) -> dict:
    assert options.get('follow_redirects') is False and options.get('headers') and 'User-Agent' in options['headers']
    rel = url.removeprefix(INSTALL['stackUrl'] + '/console/') or 'index.html'
    assert options.get('max_bytes') == len(CONSOLE_FILES[rel])
    return {'url': url, 'status': 200, 'redirected': False, 'headers': [], 'body': CONSOLE_FILES[rel]}


def _package(tmp_path, template: bytes, digests: dict | None = None) -> rounds.InstalledFrom:
    (tmp_path / 'deploy.yaml').write_bytes(template)
    (tmp_path / 'console.zip').write_bytes(CONSOLE_ZIP)
    manifest = {'version': 'rc', 'sha256': {'console.zip': CONSOLE_HEX} if digests is None else digests}
    (tmp_path / 'manifest.json').write_text(json.dumps(manifest))
    return rounds.InstalledFrom(tmp_path, '4' * 40, https_request=_served_console)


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
    body = {'TemplateBody': dict(reversed(PACKAGE_BODY.items()))}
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


def test_a_package_pinning_another_server_than_the_installed_one_is_refused(tmp_path):
    stale = published_template('ghcr.io/honua-io/honua-server@sha256:' + '8' * 64)
    with pytest.raises(ValueError, match='installer.package .*Server.Image'):
        rounds.observed_identities(INSTALL, {'TemplateBody': stale.decode()}, _package(tmp_path, stale))


def test_no_body_or_no_packaged_console_is_refused(tmp_path):
    with pytest.raises(ValueError, match='no original template body'):
        rounds.observed_identities(INSTALL, {}, _package(tmp_path, PACKAGE_YAML))
    with pytest.raises(ValueError, match='console.zip'):
        rounds.observed_identities(INSTALL, {'TemplateBody': PACKAGE_YAML.decode()},
                                   _package(tmp_path, PACKAGE_YAML, {'deploy.yaml': '6' * 64}))


def test_observed_command_writes_the_package_identities_or_fails_closed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rounds, 'default_https_transport', lambda: _served_console)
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
    outputs = rounds.regenerate_lock(tmp_path / 'platform-manifest.yaml', CANDIDATE.id, lock)
    assert (outputs['installer_sha'], outputs['geospatial_grpc_sha'], outputs['console_sha']) == \
        ('4' * 40, '7' * 40, CONSOLE_SHA)
    with pytest.raises(ValueError, match='does not regenerate'):
        rounds.regenerate_lock(tmp_path / 'platform-manifest.yaml', 'sha256:' + '0' * 64, lock)


def test_row_command_writes_a_failed_receipt_and_exits_nonzero_when_the_result_is_missing(tmp_path):
    (tmp_path / 'lock.json').write_bytes(LOCK_BYTES)
    (tmp_path / 'observed.json').write_text(json.dumps(OBSERVED))
    assert rounds.main(['row', 'clients-through-waf', '--result', str(tmp_path / 'absent.json'),
                        '--lock', str(tmp_path / 'lock.json'), '--observed', str(tmp_path / 'observed.json'),
                        '--out', str(tmp_path / 'receipts')]) == 1
    written = json.loads((tmp_path / 'receipts/clients-through-waf.json').read_text())
    assert written['status'] == 'fail' and written['checks'] == {'total': 1, 'failed': 1}


def test_a_runs_itself_proof_without_its_template_identity_is_not_admitted():
    observed = rounds.runs_itself_observed({'imageDigest': OBSERVED['serverDigest'], 'harnessSha': OBSERVED['installerSha']})
    document = promise_receipt.receipt('runs-itself', LOCK_BYTES, rounds.Measured(observed, (10, 0)))
    assert admitted('runs-itself', document)['status'] != 'PASS'


def test_the_lock_is_regenerated_into_a_directory_that_does_not_exist_yet(tmp_path, monkeypatch):
    lock = tmp_path / 'lock' / 'platform-lock.json'
    monkeypatch.setattr(rounds, 'ensure_lock', lambda out, manifest: out.write_bytes(LOCK_BYTES))
    assert rounds.regenerate_lock(tmp_path / 'platform-manifest.yaml', CANDIDATE.id, lock)['candidate_id'] == CANDIDATE.id


def test_a_json_body_with_other_value_types_is_not_the_package_template():
    package = json.dumps({'Resources': {'A': {'Enabled': True, 'Count': 1}}}).encode()
    with pytest.raises(ValueError):
        rounds.packaged_template_sha256({'TemplateBody': {'Resources': {'A': {'Enabled': 1, 'Count': 1.0}}}}, package)
