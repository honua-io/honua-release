"""Every candidate-image gate here writes a receipt the v2 evaluator accepts, and only for a real pass."""
import copy
import json
from pathlib import Path
import re

import pytest
import yaml

import image_row_receipt as rows
import kept_gate_receipt
import rc2_rigor as rigor
import release_promise_v2 as promise
from test_release_promise_v2 import INSTALLER_SHA

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
SHA = '5' * 40
INDEX, AMD64, ARM64 = ('sha256:' + digit * 64 for digit in '1ab')
SCHEMA_URL = f"https://github.com/honua-io/geospatial-mcp/blob/{'7' * 40}/spec/schemas/index.json"
SCHEMA_SHA = 'sha256:' + '8' * 64
PACKAGES = {'@honua/sdk-js': '1.2.3', 'Honua.Sdk': '2.2.0', 'honua-sdk': '0.6.0', 'honua-admin': '0.5.0'}


def _artifacts(kind, *names):
    return {'artifacts': [{'kind': kind, 'coordinate': name, 'version': PACKAGES[name]} for name in names]}


LOCK = {
    'components': {
        'honua-console': {'source': {'revision': '8' * 40}},
        'honua-server': {'source': {'revision': SHA}, 'artifacts': [
            {'kind': 'image', 'coordinate': 'ghcr.io/honua-io/honua-server', 'digest': INDEX,
             'platformDigests': {'amd64': AMD64, 'arm64': ARM64}}]},
        'geospatial-grpc': {'source': {'revision': '7' * 40}},
        'honua-sdk-js': _artifacts('npm', '@honua/sdk-js'),
        'honua-sdk-dotnet': _artifacts('nuget', 'Honua.Sdk'),
        'honua-sdk-python': _artifacts('wheel', 'honua-sdk', 'honua-admin'),
        'geospatial-mcp': {'artifacts': [{'kind': 'spec', 'coordinate': SCHEMA_URL, 'version': '1.0.0+7777777',
                                          'sha256': SCHEMA_SHA}]},
    },
    'installer': {'revision': INSTALLER_SHA},
}
LOCK_BYTES = json.dumps(LOCK, sort_keys=True).encode()
CANDIDATE = promise.Candidate.from_lock(LOCK_BYTES)
CONTRACT_ROWS = {row['id']: row for row in promise.load_contract()['rows']}
REGISTRIES = rows.Registries(platforms=lambda coordinate, digest: {'amd64': AMD64, 'arm64': ARM64},
                             revisions=lambda coordinate, digest: {'amd64': SHA, 'arm64': SHA},
                             packages=lambda manifest: dict(PACKAGES), document_sha256=lambda url: SCHEMA_SHA)
PROOF_IDENTITY = {'serverSha': SHA, 'imageDigest': INDEX, 'platformLockDigest': CANDIDATE.id}
REPORT_IDENTITY = {'serverSha': SHA, 'serverDigest': INDEX, 'platformLockDigest': CANDIDATE.id}


def _aot_entry(digest):
    return {**dict.fromkeys(rigor.AOT_REQUIRED_FLAGS, True), 'platformDigest': digest, 'unhandledExceptions': 0}


def _gate(name, digest=None):
    return {'gate': name, 'status': 'pass', 'decided': 'pass', **({'imageDigest': digest} if digest else {})}


SUITE_DRIVERS = {'@honua/sdk-js': 'npm-sdk', 'honua-sdk': 'pypi-sdk', 'Honua.Sdk': 'nuget-sdk'}


def _cell(package, *steps):
    return {'cell': package, 'target': SUITE_DRIVERS.get(package, 'pypi-admin'), 'package': package,
            'version': PACKAGES[package], 'status': 'pass',
            'steps': [{'step': step, 'api': f'HonuaClient.{step}', 'status': 'pass'} for step in steps]}


def _handover(step, client, api):
    """A cross-client cell installed under one package whose step another client may run."""
    return {'cell': 'handover', 'target': 'interop', 'package': '@honua/sdk-js', 'version': PACKAGES['@honua/sdk-js'],
            'status': 'pass', 'steps': [{'step': step, 'client': f'{client} {PACKAGES[client]}', 'api': api, 'status': 'pass'}]}


def _failing(cell):
    return {**cell, 'status': 'fail', 'steps': [{**step, 'status': 'fail'} for step in cell['steps']]}


def passing(gate):
    """One gate's result files and tested digests, as a fully passing run on the candidate leaves them."""
    scan = {'overallStatus': 'pass', 'severity': 'CRITICAL'}
    results = {
        'gate-rc2-aot-regression': {'proof': {**PROOF_IDENTITY, 'architectures': {
            'amd64': _aot_entry(AMD64), 'arm64': _aot_entry(ARM64)}}},
        'gate-rc2-aot-soak': {'proof': {
            **PROOF_IDENTITY, 'architecture': 'arm64', 'platformDigest': ARM64, 'durationSeconds': 610,
            'swapDisabled': True, 'oomKillCount': 0, 'http5xxCount': 0, 'totalRequests': 5000,
            'workloadsCovered': sorted(rigor.REQUIRED_SOAK_WORKLOADS), 'memoryLimitBytes': 1 << 30,
            'peakRssBytes': 600_000_000, 'warmupRssBytes': 500_000_000, 'finalRssBytes': 550_000_000,
            'p50LatencyMs': 5, 'p95LatencyMs': 20, 'p99LatencyMs': 40}},
        'gate-security-regression': {
            'report': {'status': 'PASS', 'candidate': REPORT_IDENTITY, 'summary': {'total': 30, 'passed': 30, 'failed': 0}},
            'fuzz': {'status': 'PASS', 'candidate': {'serverSha': SHA, 'serverDigest': INDEX},
                     'summary': {'surfaces': 6, 'casesExecuted': 400, 'failed': 0}},
            'container': {'restartCount': 0}},
        'gate-agent-safety': {
            'verdict': {**PROOF_IDENTITY, 'status': 'PASS', 'assertions': {
                'live': True, 'allMutatingRoutesChecked': True, 'proposalOnly': True, 'agentIdentityAudited': True}},
            'report': {'operations': [{}] * 3, 'routes': [{}] * 4, 'findings': {'unchecked': [], 'notProposal': []}}},
        'gate-sbom': {'gate-report': {**scan, 'gates': [
            _gate('sbom-platform'), _gate('sbom-server-image-amd64', AMD64), _gate('sbom-server-image-arm64', ARM64)]}},
        'gate-security': {'gate-report': {**scan, 'gates': [
            _gate('security-repo'), _gate('security-findings'), _gate('security-image-honua-server-amd64', AMD64),
            _gate('security-image-honua-server-arm64', ARM64)]}},
        'gate-contract': {'gate-report': {**scan, 'gates': [
            _gate('contract-proto'), _gate('contract-rest-sdk'), _gate('contract-suppression')]}},
        'gate-contract-live': {
            'live': {'status': 'pass'},
            'clients': {'status': 'pass', 'server': {'sourceSha': SHA, 'image': f'ghcr.io/honua-io/honua-server@{INDEX}'},
                        'results': [*(_cell(package, *rows.SDK_OPERATIONS) for package in rows.SDK_PACKAGES),
                                    _cell('honua-admin')]}},
    }[gate]
    tested = {'gate-security-regression': {'arm64': ARM64}, 'gate-agent-safety': {'index': INDEX},
              'gate-contract-live': {'index': INDEX}}.get(gate, {})
    return rows.Evidence(LOCK_BYTES, {}, copy.deepcopy(results), tested, REGISTRIES)


def problem(gate, evidence, candidate=CANDIDATE):
    document = rows.build_receipt(gate, evidence)
    found = promise.receipt_problem(document, CONTRACT_ROWS[rows.PRODUCERS[gate].row], candidate)
    assert (found is None) == (document['status'] == 'pass') or candidate is not CANDIDATE
    return found


def replaced(evidence, path, value):
    """The evidence with one value at `path` of its result files replaced."""
    results = copy.deepcopy(evidence.results)
    target = results
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return evidence._replace(results=results)


GATES = sorted(rows.PRODUCERS)


@pytest.mark.parametrize('gate', GATES)
def test_a_passing_gate_writes_the_receipt_the_evaluator_accepts(gate):
    assert problem(gate, passing(gate)) is None


@pytest.mark.parametrize('gate', GATES)
def test_a_receipt_passes_no_other_candidate(gate):
    other = promise.Candidate('sha256:' + '9' * 64, CANDIDATE.identities, SHA)
    assert problem(gate, passing(gate), other) == 'receipt names another candidate'


@pytest.mark.parametrize('gate, name', [(gate, name) for gate in GATES for name in passing(gate).results])
def test_a_missing_result_file_is_never_a_pass(gate, name):
    assert problem(gate, replaced(passing(gate), [name], None))


@pytest.mark.parametrize('gate', GATES)
def test_an_image_outside_the_pinned_index_is_never_a_pass(gate):
    evidence = passing(gate)
    foreign = REGISTRIES.__class__(**{**vars(REGISTRIES), 'platforms': lambda *_: {'amd64': INDEX, 'arm64': INDEX},
                                      'revisions': lambda *_: {'amd64': SHA, 'arm64': 'f' * 40}})
    tested = dict.fromkeys(evidence.tested, 'sha256:' + 'f' * 64)
    assert problem(gate, evidence._replace(registries=foreign, tested=tested))


@pytest.mark.parametrize('gate, path, value', [
    ('gate-rc2-aot-regression', ['proof', 'architectures', 'arm64', 'wmsGetMap'], False),
    ('gate-rc2-aot-regression', ['proof', 'architectures', 'arm64'], {}),
    ('gate-rc2-aot-regression', ['proof', 'platformLockDigest'], 'sha256:' + '9' * 64),
    ('gate-rc2-aot-regression', ['proof', 'imageDigest'], 'sha256:' + '9' * 64),
    ('gate-rc2-aot-soak', ['proof', 'oomKillCount'], 1),
    ('gate-rc2-aot-soak', ['proof', 'platformDigest'], None),
    ('gate-rc2-aot-soak', ['proof', 'architecture'], None),
    ('gate-security-regression', ['report', 'summary'], {'total': 30, 'failed': 1}),
    ('gate-security-regression', ['report', 'summary'], {'total': 0, 'failed': 0}),
    ('gate-security-regression', ['report', 'candidate', 'platformLockDigest'], ''),
    ('gate-security-regression', ['fuzz', 'summary', 'casesExecuted'], 0),
    ('gate-security-regression', ['fuzz', 'status'], 'FAIL'),
    ('gate-security-regression', ['container', 'restartCount'], 1),
    ('gate-agent-safety', ['report', 'findings', 'notProposal'], ['createService']),
    ('gate-agent-safety', ['report', 'routes'], []),
    ('gate-agent-safety', ['verdict', 'assertions', 'proposalOnly'], False),
    ('gate-agent-safety', ['verdict', 'assertions'], {'live': True, 'proposalOnly': True}),
    ('gate-agent-safety', ['verdict', 'status'], 'FAIL'),
    ('gate-sbom', ['gate-report', 'gates', 1, 'imageDigest'], None),
    ('gate-sbom', ['gate-report', 'gates', 1, 'imageDigest'], ARM64),
    ('gate-sbom', ['gate-report', 'gates', 0, 'status'], 'blocked'),
    ('gate-sbom', ['gate-report', 'gates'], []),
    ('gate-security', ['gate-report', 'gates', 1], _gate('security-repo')),
    ('gate-security', ['gate-report', 'severity'], 'UNKNOWN'),
    ('gate-contract', ['gate-report', 'overallStatus'], 'blocked'),
    ('gate-contract-live', ['live', 'status'], 'blocked'),
    ('gate-contract-live', ['clients', 'status'], 'blocked'),
    ('gate-contract-live', ['clients', 'server', 'image'], 'ghcr.io/honua-io/honua-server@sha256:' + '9' * 64),
    ('gate-contract-live', ['clients', 'results', 3, 'version'], '0.4.0'),
    ('gate-contract-live', ['clients', 'results', 3, 'status'], 'blocked'),
    *[('gate-contract-live', ['clients', 'results', sdk, 'steps', step, field], value)
      for sdk in range(3) for step in range(3) for field, value in (('status', 'blocked'), ('step', 'other'))],
])
def test_one_failed_check_fails_the_row(gate, path, value):
    import re
    reason = problem(gate, replaced(passing(gate), path, value))
    assert isinstance(reason, str) and re.fullmatch(r'[1-9]\d* of [1-9]\d* checks failed', reason), reason


@pytest.mark.parametrize('architecture', ['aarch64', 'arm64'])
def test_a_soak_proof_without_a_tested_digest_cannot_claim_the_server_digest(architecture):
    proof = {**passing('gate-rc2-aot-soak').results['proof'], 'architecture': architecture}
    del proof['platformDigest']
    evidence = passing('gate-rc2-aot-soak')._replace(results={'proof': proof})
    assert 'serverDigest' not in rows.build_receipt('gate-rc2-aot-soak', evidence)['observed']
    assert problem('gate-rc2-aot-soak', evidence)


def test_a_soak_proof_on_an_unpublished_architecture_cannot_claim_the_server_digest():
    assert problem('gate-rc2-aot-soak', replaced(passing('gate-rc2-aot-soak'), ['proof', 'architecture'], 'aarch64'))


def _suite_with(*cells, without=None):
    """The passing suite with one SDK's `without` step removed and `cells` added."""
    evidence = passing('gate-contract-live')
    results = evidence.results['clients']['results']
    if without:
        package, operation = without
        for cell in results:
            if cell['package'] == package:
                cell['steps'] = [step for step in cell['steps'] if step['step'] != operation]
    results.extend(cells)
    return evidence


@pytest.mark.parametrize('package', rows.SDK_PACKAGES)
@pytest.mark.parametrize('operation', rows.SDK_OPERATIONS)
def test_a_command_line_step_is_no_sdk_operation(package, operation):
    missing = (package, operation)
    command = f'honua admin {operation} --yes'
    assert problem('gate-contract-live', _suite_with(without=missing))
    assert problem('gate-contract-live', _suite_with(_handover(operation, package, command), without=missing))
    workflow = {**_cell(package, operation), 'target': 'npm-cli'}
    assert problem('gate-contract-live', _suite_with(workflow, without=missing))
    assert problem('gate-contract-live', _suite_with(_handover(operation, package, ''), without=missing))


def test_a_handover_step_counts_for_the_client_that_ran_it_and_not_for_its_cell():
    missing = ('honua-sdk', 'import')
    assert problem('gate-contract-live', _suite_with(_handover('import', 'honua-sdk', 'honua_sdk.Client.upload'), without=missing)) is None
    assert problem('gate-contract-live', _suite_with(_handover('import', 'Honua.Sdk', 'IClient.Upload'), without=missing))
    assert problem('gate-contract-live', _suite_with(_failing(_handover('import', 'honua-sdk', 'honua_sdk.Client.upload'))))


@pytest.mark.parametrize('gate', ['gate-contract', 'gate-contract-live'])
def test_sdk_versions_must_cover_every_locked_coordinate(gate):
    changed = rows.Registries(**{**vars(REGISTRIES), 'document_sha256': lambda url: 'sha256:' + '0' * 64})
    assert problem(gate, passing(gate)._replace(registries=changed))


@pytest.mark.parametrize('package', sorted(PACKAGES))
def test_the_registry_versions_must_all_be_verified(package):
    partial = {name: version for name, version in PACKAGES.items() if name != package}
    changed = rows.Registries(**{**vars(REGISTRIES), 'packages': lambda manifest: partial})
    assert problem('gate-contract', passing('gate-contract')._replace(registries=changed))


def test_main_regenerates_the_lock_and_refuses_another_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr('round_receipts.ensure_lock', lambda lock, manifest: lock.write_bytes(LOCK_BYTES))
    (tmp_path / 'platform-manifest.yaml').write_text('components: {}\n')
    (tmp_path / 'report.json').write_text(json.dumps(passing('gate-agent-safety').results['report']))
    (tmp_path / 'verdict.json').write_text(json.dumps(passing('gate-agent-safety').results['verdict']))
    argv = ['--gate', 'gate-agent-safety', '--manifest', str(tmp_path / 'platform-manifest.yaml'),
            '--result', f'report={tmp_path / "report.json"}', '--result', f'verdict={tmp_path / "verdict.json"}',
            '--tested', f'index={INDEX}', '--out', str(tmp_path / 'receipts'), '--candidate-id']
    assert rows.main([*argv, 'sha256:' + '9' * 64]) == 1
    assert not (tmp_path / 'receipts').exists()
    assert rows.main([*argv, CANDIDATE.id]) == 0
    document = json.loads((tmp_path / 'receipts/agent-default-deny.json').read_text())
    assert promise.receipt_problem(document, CONTRACT_ROWS['agent-default-deny'], CANDIDATE) is None
    assert rows.main([*argv, CANDIDATE.id, '--tested', 'index=']) == 1
    frozen = tmp_path / 'platform-lock.json'
    for content, code in ((LOCK_BYTES, 0), (b'{}', 1)):
        frozen.write_bytes(content)
        assert rows.main([*argv, CANDIDATE.id, '--lock', str(frozen)]) == code


@pytest.fixture(scope='module')
def manifest():
    return yaml.safe_load((ROOT / 'platform-manifest.yaml').read_text(encoding='utf-8'))


def test_the_manifest_packages_and_schema_documents_are_the_locked_sdk_versions(manifest, tmp_path):
    kept_gate_receipt.ensure_lock(tmp_path / 'lock.json', ROOT / 'platform-manifest.yaml')
    lock_bytes = (tmp_path / 'lock.json').read_bytes()
    pinned = {item['coordinate']: item['sha256'] for item in json.loads(lock_bytes)['components']['geospatial-mcp']['artifacts']}
    evidence = rows.Evidence(lock_bytes, manifest, {}, {}, rows.Registries(document_sha256=pinned.get))
    packages = {pin['package']: pin['version'] for pin in manifest['clientArtifacts'].values()}
    assert {**packages, **rows.observed_schema_versions(evidence)} == evidence.candidate.identities['sdkVersions']
    cells = json.loads((ROOT / 'certification/installed-clients/matrix.json').read_text())['cells']
    assert {manifest['clientArtifacts'][cell['artifact']]['package'] for cell in cells
            if cell['status'] == 'active'} == set(packages)
