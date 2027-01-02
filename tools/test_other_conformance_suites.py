"""Fail-closed unit tests for the other-conformance-suites producer and normalizer."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
import yaml

from candidate_lock_file import MANIFEST, ReleaseRepository, canonical_bytes, sha256
import other_conformance_suites as ocs

SOURCE_SHA = 'a' * 40
IMAGE_DIGEST = 'sha256:' + 'b' * 64
OTHER_DIGEST = 'sha256:' + 'c' * 64
OTHER_SHA = 'd' * 40
IMAGE_REF = f'ghcr.io/honua-io/honua-server@{IMAGE_DIGEST}'
OBSERVED_AT = '2026-12-10T10:30:00Z'
RUN_URL = 'https://github.com/honua-io/honua-release/actions/runs/9001'


def make_candidate_lock(
    source_sha: str = SOURCE_SHA, digest: str = IMAGE_DIGEST,
    source_commit: str | None = None, manifest_sha256: str | None = None,
) -> bytes:
    doc: dict = {
        'platformRelease': '2026.1-rc.4',
        'previousRelease': {'tag': '2026.1-rc.3'},
        'components': {
            'honua-server': {
                'sourceRevision': source_sha,
                'artifacts': [{
                    'kind': 'image',
                    'coordinate': 'ghcr.io/honua-io/honua-server:2026.1-rc.4',
                    'digest': digest,
                    'platformDigests': {'amd64': digest, 'arm64': digest},
                }],
            },
        },
    }
    if source_commit is not None and manifest_sha256 is not None:
        doc['source'] = {'repository': 'honua-io/honua-release', 'commit': source_commit, 'manifestSha256': manifest_sha256}
    return canonical_bytes(doc)


def _write_json(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + '\n', encoding='utf-8')


def _write_edr(suite_dir: Path, pin: ocs.CandidatePin) -> None:
    _write_json(suite_dir / 'cite-edr-diagnostic.json', {
        'schema': ocs.EDR_SCHEMA,
        'status': 'diagnostic-green',
        'candidate': {'sourceSha': pin.source_sha, 'imageDigest': pin.image_digest},
        'infrastructureErrors': [],
        'totals': {'total': 12, 'passed': 12, 'failed': 0, 'skipped': 0, 'canttell': 0},
    })


def _write_coveragejson(suite_dir: Path, pin: ocs.CandidatePin) -> None:
    raw = {'schema': 'honua.coveragejson-raw-results/v1', 'result': 'pass', 'total_tests': 3, 'failed_tests': 0}
    raw_bytes = (json.dumps(raw, indent=2, sort_keys=True) + '\n').encode('utf-8')
    suite_dir.mkdir(parents=True, exist_ok=True)
    (suite_dir / 'coveragejson-raw-results.json').write_bytes(raw_bytes)
    raw_digest = sha256(raw_bytes)
    payload = {'raw_results_sha256': raw_digest, 'tests': [{'test_id': 't1', 'result': 'pass'}]}
    receipt = {
        'schema': ocs.COVJSON_RECEIPT_SCHEMA,
        'result': 'pass',
        'payload_base64': base64.b64encode(ocs._canonical_compact_bytes(payload)).decode('ascii'),
        'identity': {'source_sha': pin.source_sha, 'image_digest': pin.image_digest},
    }
    evidence = {
        'schema': ocs.COVJSON_SCHEMA,
        'evidence_digest': sha256(ocs._canonical_compact_bytes(receipt)),
        'raw_results_sha256': raw_digest,
        'receipt': receipt,
    }
    _write_json(suite_dir / 'coveragejson-evidence.json', evidence)


def _write_geotiff(suite_dir: Path, pin: ocs.CandidatePin) -> None:
    _write_json(suite_dir / 'evidence.json', {
        'schema': ocs.GEOTIFF_SCHEMA,
        'candidate': {'serverImage': pin.image_ref, 'sourceSha': pin.source_sha},
        'ets': {'pinnedCommitSha': '9' * 40, 'observedCommitSha': '9' * 40},
        'allApplicablePassed': True,
        'operations': [
            {
                'id': 'wcs20.get-coverage.geotiff', 'applicability': 'applicable', 'verdict': 'pass',
                'counts': {'total': 5, 'passed': 5, 'failed': 0, 'skipped': 0, 'canttell': 0}, 'errors': [],
            },
            {'id': 'imageserver.export-tiles.tiff-zip', 'applicability': 'excluded', 'verdict': 'excluded'},
        ],
    })


def _write_cng(suite_dir: Path, pin: ocs.CandidatePin) -> None:
    _write_json(suite_dir / 'protocol-certification-fragment.json', {
        'schema': ocs.CNG_SCHEMA,
        'candidate': {'source_sha': pin.source_sha, 'image_digest': pin.image_digest},
        'cell_receipt': {'governed_cells': 10, 'executed': 9, 'passed': 9},
        'observations': [
            {'surface': 'geoparquet', 'hard_gated': True, 'executed': True, 'result': 'pass'},
            {'surface': 'hdf5', 'hard_gated': False, 'executed': False, 'result': 'skip'},
        ],
    })


def _write_ogc(suite_dir: Path, pin: ocs.CandidatePin, validators: tuple[str, ...]) -> None:
    _write_json(suite_dir / 'candidate.json', {
        'sourceSha': pin.source_sha, 'image': 'honua-server:latest', 'imageRevision': pin.source_sha,
    })
    rows = ''.join(f'{name}\t0\n' for name in validators)
    (suite_dir / 'validator-status.tsv').write_text(rows, encoding='utf-8')


def populate_passing_suites(results_dir: Path, lock_bytes: bytes, prefix: str = '') -> ocs.CandidatePin:
    pin = ocs.extract_candidate_pin(lock_bytes)
    _write_edr(results_dir / f'{prefix}edr', pin)
    _write_coveragejson(results_dir / f'{prefix}coveragejson', pin)
    _write_geotiff(results_dir / f'{prefix}geotiff', pin)
    _write_cng(results_dir / f'{prefix}cng', pin)
    _write_ogc(results_dir / f'{prefix}ogc-api-building-block', pin, ocs.BUILDING_BLOCK_VALIDATORS)
    _write_ogc(results_dir / f'{prefix}ogc-api-maps', pin, ocs.MAPS_VALIDATORS)
    for suite in ocs.SUITE_IDS:
        observed = ocs.ObservedImage(pin.image_ref, pin.image_digest, pin.source_sha, OBSERVED_AT)
        _write_json(results_dir / f'{prefix}{suite}/suite-provenance.json', ocs.write_suite_provenance(pin, suite, observed))
    return pin


def all_jobs_success() -> dict[str, str]:
    return {'prepare': 'success', **{suite: 'success' for suite in ocs.SUITE_IDS}}


def test_all_six_passing_suites_emit_candidate_bound_pass(tmp_path):
    lock_bytes = make_candidate_lock()
    populate_passing_suites(tmp_path, lock_bytes, prefix=ocs.ARTIFACT_PREFIX)
    result = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(tmp_path, all_jobs_success()))
    assert result['schema'] == ocs.CASE_RESULTS_SCHEMA
    assert result['producer'] == ocs.PRODUCER
    assert result['candidateLockSha256'] == sha256(lock_bytes)
    assert result['cases'] == [{
        'id': ocs.CASE_ID, 'status': ocs.PASSED,
        'detail': 'all 6 conformance suites passed (edr, coveragejson, geotiff, cng, ogc-api-building-block, ogc-api-maps)',
        'evidence': RUN_URL, 'observedAt': OBSERVED_AT, 'tested': {'serverDigest': IMAGE_DIGEST},
    }]


@pytest.mark.parametrize('missing_suite', ocs.SUITE_IDS)
def test_missing_suite_fails_closed(tmp_path, missing_suite):
    lock_bytes = make_candidate_lock()
    populate_passing_suites(tmp_path, lock_bytes)
    for child in (tmp_path / missing_suite).iterdir():
        child.unlink()
    (tmp_path / missing_suite).rmdir()
    result = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(tmp_path, all_jobs_success()))
    assert result['cases'][0]['status'] == ocs.FAILED
    assert missing_suite in result['cases'][0]['detail']


@pytest.mark.parametrize('suite_id', ocs.SUITE_IDS)
def test_failed_suite_job_fails_even_with_passing_artifact(tmp_path, suite_id):
    lock_bytes = make_candidate_lock()
    populate_passing_suites(tmp_path, lock_bytes)
    jobs = all_jobs_success()
    jobs[suite_id] = 'failure'
    result = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(tmp_path, jobs))
    assert result['cases'][0]['status'] == ocs.FAILED
    assert f'{suite_id}: job finished failure' in result['cases'][0]['detail']


def _spoil_edr_status(root: Path) -> None:
    path = root / 'edr/cite-edr-diagnostic.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['status'] = 'diagnostic-red'
    _write_json(path, doc)


def _spoil_edr_digest(root: Path) -> None:
    path = root / 'edr/cite-edr-diagnostic.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['candidate']['imageDigest'] = OTHER_DIGEST
    _write_json(path, doc)


def _spoil_covjson_digest(root: Path) -> None:
    path = root / 'coveragejson/coveragejson-evidence.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['receipt']['result'] = 'fail'
    doc['evidence_digest'] = sha256(ocs._canonical_compact_bytes(doc['receipt']))
    _write_json(path, doc)


def _spoil_covjson_tamper(root: Path) -> None:
    path = root / 'coveragejson/coveragejson-evidence.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['evidence_digest'] = OTHER_DIGEST
    _write_json(path, doc)


def _spoil_geotiff_fail(root: Path) -> None:
    path = root / 'geotiff/evidence.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['allApplicablePassed'] = False
    _write_json(path, doc)


def _spoil_geotiff_image(root: Path) -> None:
    path = root / 'geotiff/evidence.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['candidate']['serverImage'] = f'ghcr.io/honua-io/honua-server@{OTHER_DIGEST}'
    _write_json(path, doc)


def _spoil_cng_hard_gated(root: Path) -> None:
    path = root / 'cng/protocol-certification-fragment.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['observations'][0]['result'] = 'skip'
    _write_json(path, doc)


def _spoil_cng_digest(root: Path) -> None:
    path = root / 'cng/protocol-certification-fragment.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['candidate']['image_digest'] = OTHER_DIGEST
    _write_json(path, doc)


def _spoil_bb_validator(root: Path) -> None:
    (root / 'ogc-api-building-block/validator-status.tsv').write_text(
        'cql2\t0\nmvt\t1\nmaps\t0\nschemathesis\t0\n', encoding='utf-8',
    )


def _spoil_bb_missing_validator(root: Path) -> None:
    (root / 'ogc-api-building-block/validator-status.tsv').write_text('cql2\t0\nmvt\t0\nmaps\t0\n', encoding='utf-8')


def _spoil_maps_validator(root: Path) -> None:
    (root / 'ogc-api-maps/validator-status.tsv').write_text('maps\t1\n', encoding='utf-8')


def _spoil_maps_lock(root: Path) -> None:
    path = root / 'ogc-api-maps/suite-provenance.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['candidateLockSha256'] = OTHER_DIGEST
    _write_json(path, doc)


def _spoil_edr_skipped(root: Path) -> None:
    path = root / 'edr/cite-edr-diagnostic.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['totals'].update(passed=11, skipped=1)
    _write_json(path, doc)


def _spoil_covjson_raw_sha(root: Path) -> None:
    path = root / 'coveragejson/coveragejson-raw-results.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['total_tests'] = 99
    _write_json(path, doc)


def _spoil_geotiff_ets_sha(root: Path) -> None:
    path = root / 'geotiff/evidence.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['ets']['observedCommitSha'] = OTHER_SHA
    _write_json(path, doc)


def _spoil_geotiff_op_failed(root: Path) -> None:
    path = root / 'geotiff/evidence.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['operations'][0]['verdict'] = 'fail'
    _write_json(path, doc)


def _spoil_maps_duplicate_validator(root: Path) -> None:
    (root / 'ogc-api-maps/validator-status.tsv').write_text('maps\t0\nmaps\t0\n', encoding='utf-8')


SPOILERS = {
    'edr diagnostic-red': ('edr', _spoil_edr_status),
    'edr wrong image digest': ('edr', _spoil_edr_digest),
    'edr skipped test': ('edr', _spoil_edr_skipped),
    'coveragejson failed receipt': ('coveragejson', _spoil_covjson_digest),
    'coveragejson tampered digest': ('coveragejson', _spoil_covjson_tamper),
    'coveragejson raw_results_sha256 mismatch': ('coveragejson', _spoil_covjson_raw_sha),
    'geotiff not all applicable passed': ('geotiff', _spoil_geotiff_fail),
    'geotiff wrong server image': ('geotiff', _spoil_geotiff_image),
    'geotiff ets commit mismatch': ('geotiff', _spoil_geotiff_ets_sha),
    'geotiff operation failed with allApplicablePassed true': ('geotiff', _spoil_geotiff_op_failed),
    'cng hard-gated cell skipped': ('cng', _spoil_cng_hard_gated),
    'cng wrong image digest': ('cng', _spoil_cng_digest),
    'building-block validator failed': ('ogc-api-building-block', _spoil_bb_validator),
    'building-block validator omitted': ('ogc-api-building-block', _spoil_bb_missing_validator),
    'maps validator failed': ('ogc-api-maps', _spoil_maps_validator),
    'maps duplicate validator row': ('ogc-api-maps', _spoil_maps_duplicate_validator),
    'maps wrong candidate lock': ('ogc-api-maps', _spoil_maps_lock),
}


def test_failed_prepare_job_fails_closed(tmp_path):
    lock_bytes = make_candidate_lock()
    populate_passing_suites(tmp_path, lock_bytes)
    jobs = all_jobs_success()
    jobs['prepare'] = 'failure'
    result = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(tmp_path, jobs))
    assert result['cases'][0]['status'] == ocs.FAILED
    assert 'prepare: job finished failure' in result['cases'][0]['detail']


@pytest.mark.parametrize(('expected_suite', 'spoil'), SPOILERS.values(), ids=SPOILERS.keys())
def test_failing_or_mismatched_suite_fails_other_conformance(tmp_path, expected_suite, spoil):
    lock_bytes = make_candidate_lock()
    populate_passing_suites(tmp_path, lock_bytes)
    spoil(tmp_path)
    result = ocs.normalize_suite_results(lock_bytes, RUN_URL, ocs.NormalizeInputs(tmp_path, all_jobs_success()))
    assert result['cases'][0]['status'] == ocs.FAILED
    assert expected_suite in result['cases'][0]['detail']


def test_extract_candidate_cut_at_reads_manifest_and_fails_closed():
    class FakeRepo:
        def __init__(self, content: bytes):
            self._content = content

        def file(self, commit: str, path: str) -> bytes:
            assert commit == SOURCE_SHA and path == MANIFEST
            return self._content

    good_manifest = b'protocolCertification:\n  candidateCutAt: "2026-12-27T04:18:56Z"\n'
    good_lock = make_candidate_lock(source_commit=SOURCE_SHA, manifest_sha256=sha256(good_manifest))
    assert ocs.extract_candidate_cut_at(good_lock, FakeRepo(good_manifest)) == '2026-12-27T04:18:56Z'
    with pytest.raises(ValueError, match='source metadata'):
        ocs.extract_candidate_cut_at(make_candidate_lock(), FakeRepo(good_manifest))
    with pytest.raises(ValueError, match='manifestSha256'):
        ocs.extract_candidate_cut_at(good_lock, FakeRepo(b'protocolCertification:\n  candidateCutAt: "2026-12-28T00:00:00Z"\n'))
    naive = b'protocolCertification:\n  candidateCutAt: "2026-12-27T04:18:56"\n'
    with pytest.raises(ValueError, match='candidateCutAt'):
        ocs.extract_candidate_cut_at(make_candidate_lock(source_commit=SOURCE_SHA, manifest_sha256=sha256(naive)), FakeRepo(naive))


def test_cli_extract_and_write_provenance(tmp_path):
    repo = ReleaseRepository()
    head = repo.commit('HEAD')
    manifest_bytes = repo.file(head, MANIFEST)
    expected_cut_at = yaml.safe_load(manifest_bytes)['protocolCertification']['candidateCutAt']
    lock_bytes = make_candidate_lock(source_commit=head, manifest_sha256=sha256(manifest_bytes))
    lock_path = tmp_path / 'candidate-lock.json'
    lock_path.write_bytes(lock_bytes)
    gh_out = tmp_path / 'github_output.txt'
    assert ocs.main(['extract-lock', '--lock', str(lock_path), '--github-output', str(gh_out)]) == 0
    lines = dict(line.split('=', 1) for line in gh_out.read_text(encoding='utf-8').splitlines())
    assert lines['candidate_lock_sha256'] == sha256(lock_bytes)
    assert lines['server_image_ref'] == IMAGE_REF and lines['server_source_sha'] == SOURCE_SHA
    assert lines['candidate_cut_at'] == expected_cut_at

    prov_path = tmp_path / 'prov.json'
    assert ocs.main([
        'write-provenance', '--lock', str(lock_path), '--suite', 'ogc-api-maps',
        '--image-ref', IMAGE_REF, '--observed-digest', IMAGE_DIGEST, '--observed-revision', SOURCE_SHA, '--observed-at', OBSERVED_AT,
        '--out', str(prov_path),
    ]) == 0
    assert ocs.main([
        'write-provenance', '--lock', str(lock_path), '--suite', 'ogc-api-maps',
        '--image-ref', IMAGE_REF, '--observed-digest', OTHER_DIGEST, '--observed-revision', SOURCE_SHA, '--observed-at', OBSERVED_AT,
        '--out', str(tmp_path / 'bad.json'),
    ]) == 1


def test_cli_normalize_passes_then_fails_closed(tmp_path):
    lock_bytes = make_candidate_lock()
    lock_path = tmp_path / 'candidate-lock.json'
    lock_path.write_bytes(lock_bytes)
    results_dir = tmp_path / 'suites'
    populate_passing_suites(results_dir, lock_bytes, prefix=ocs.ARTIFACT_PREFIX)
    out = tmp_path / 'case-results.json'
    jobs_json = json.dumps({name: {'result': 'success'} for name in ('prepare', *ocs.SUITE_IDS)})
    assert ocs.main([
        'normalize', '--lock', str(lock_path), '--results-dir', str(results_dir),
        '--jobs-json', jobs_json, '--run-url', RUN_URL, '--out', str(out),
    ]) == 0
    assert json.loads(out.read_text(encoding='utf-8'))['cases'][0]['status'] == ocs.PASSED

    (results_dir / 'other-conformance-ogc-api-maps/validator-status.tsv').write_text('maps\t1\n', encoding='utf-8')
    assert ocs.main([
        'normalize', '--lock', str(lock_path), '--results-dir', str(results_dir),
        '--jobs-json', jobs_json, '--run-url', RUN_URL, '--out', str(out),
    ]) == 1
    assert json.loads(out.read_text(encoding='utf-8'))['cases'][0]['status'] == ocs.FAILED
