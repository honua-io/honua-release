"""Image admission uses measured bytes and the requested release profile."""
import argparse
import datetime as dt
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile

import pytest
import candidate_lock_fake as candidate_lock
import emit_live_promise_receipts as emitter
import oci_image_size
import release_promise as p
from test_release_promise import aggregate, run, CANDIDATE, NOW


@pytest.mark.parametrize('size', [None, True, '350000000', 0, -1, 370_000_001])
def test_aot_receipt_requires_positive_integer_bytes_within_rc_budget(size):
    row = next(row for row in p.load_contract() if row['id'] == 'cloud-image-aot')
    record = run(row)
    record['reports'][0]['imageSizeBytes'] = size
    assert p.evaluate_row(row, [record], (CANDIDATE, NOW))['status'] == 'invalid'


def test_aot_receipt_preserves_measured_bytes_for_profile_admission():
    row = next(row for row in p.load_contract() if row['id'] == 'cloud-image-aot')
    record = run(row)
    record['reports'][0]['imageSizeBytes'] = 370_000_000
    result = p.evaluate_row(row, [record], (CANDIDATE, NOW))
    assert result['status'] == 'PASS'
    assert result['imageSizeBytes'] == 370_000_000


@pytest.mark.parametrize('case', [
    ('rc', 370_000_000, True), ('rc', 370_000_001, False),
    ('ga', 350_000_000, True), ('ga', 350_000_001, False),
    ('ga', 370_000_000, False), ('rc', None, False), ('rc', True, False),
])
def test_aggregate_enforces_requested_image_budget(case, monkeypatch):
    profile, size, expected = case
    monkeypatch.setattr(p.outcomes, 'report_valid', lambda *args: True)
    report = aggregate()
    next(row for row in report['rows'] if row['id'] == 'cloud-image-aot')['imageSizeBytes'] = size
    assert p.report_valid(report, profile, NOW) is expected


@pytest.mark.parametrize('case', [('rc', 0), ('ga', 1)])
def test_cli_applies_requested_image_budget(case, monkeypatch, tmp_path):
    profile, expected = case
    output = tmp_path / 'report.json'
    args = argparse.Namespace(server_sha=CANDIDATE.server_sha,
                              server_digest=CANDIDATE.server_digest,
                              platform_lock=CANDIDATE.platform_lock, profile=profile, out=str(output))
    row = {'id': 'cloud-image-aot', 'status': 'PASS', 'required': ['rc', 'ga'],
           'imageSizeBytes': 370_000_000, 'observedAt': '2026-11-14T00:00:00Z'}
    monkeypatch.setattr(p, 'arguments', lambda: (None, args))
    monkeypatch.setattr(p, 'collect', lambda *args: {})
    monkeypatch.setattr(p, 'evaluate', lambda *args: [row])
    monkeypatch.setattr(p.outcomes, 'report_valid', lambda *args: True)
    monkeypatch.setenv('GH_TOKEN', 'test-token')
    assert p.main() == expected
    assert json.loads(output.read_text())['status'] == ('pass' if expected == 0 else 'fail')


def _add_tar_bytes(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(payload)
    archive.addfile(info, io.BytesIO(payload))


def _write_oci_archive(path: Path, layers: list[bytes], media_type: str) -> str:
    diff_ids = ['sha256:' + hashlib.sha256(layer).hexdigest() for layer in layers]
    config = json.dumps({'rootfs': {'type': 'layers', 'diff_ids': diff_ids}}).encode()
    config_digest = 'sha256:' + hashlib.sha256(config).hexdigest()
    layer_blobs = []
    descriptors = []
    for raw in layers:
        blob = gzip.compress(raw) if media_type.endswith('+gzip') else raw
        digest = 'sha256:' + hashlib.sha256(blob).hexdigest()
        layer_blobs.append((digest, blob))
        descriptors.append({'mediaType': media_type, 'digest': digest, 'size': len(blob)})
    manifest = json.dumps({
        'config': {'digest': config_digest, 'size': len(config)},
        'layers': descriptors,
    }).encode()
    manifest_digest = 'sha256:' + hashlib.sha256(manifest).hexdigest()
    index = json.dumps({'manifests': [{'digest': manifest_digest, 'size': len(manifest)}]}).encode()
    with tarfile.open(path, 'w') as archive:
        _add_tar_bytes(archive, 'index.json', index)
        _add_tar_bytes(archive, 'blobs/sha256/' + manifest_digest.split(':')[1], manifest)
        _add_tar_bytes(archive, 'blobs/sha256/' + config_digest.split(':')[1], config)
        for digest, blob in layer_blobs:
            _add_tar_bytes(archive, 'blobs/sha256/' + digest.split(':')[1], blob)
    return config_digest


def _write_docker_save_archive(path: Path, layers: list[bytes]) -> str:
    diff_ids = ['sha256:' + hashlib.sha256(layer).hexdigest() for layer in layers]
    config = json.dumps({'rootfs': {'type': 'layers', 'diff_ids': diff_ids}}).encode()
    config_hex = hashlib.sha256(config).hexdigest()
    manifest = [{'Config': f'{config_hex}.json', 'Layers': [f'layer-{i}.tar' for i in range(len(layers))]}]
    with tarfile.open(path, 'w') as archive:
        _add_tar_bytes(archive, 'manifest.json', json.dumps(manifest).encode())
        _add_tar_bytes(archive, f'{config_hex}.json', config)
        for idx, raw in enumerate(layers):
            _add_tar_bytes(archive, f'layer-{idx}.tar', raw)
    return 'sha256:' + config_hex


def test_oci_archive_measures_verified_uncompressed_layer_bytes(tmp_path):
    layers = [b'a' * 120_000, b'b' * 85_000]
    archive_path = tmp_path / 'oci.tar'
    image_id = _write_oci_archive(archive_path, layers, 'application/vnd.oci.image.layer.v1.tar+gzip')
    assert archive_path.stat().st_size < sum(len(layer) for layer in layers)
    assert oci_image_size.saved_image_uncompressed_bytes(archive_path, image_id) == 205_000


def test_docker_save_archive_measures_verified_uncompressed_layer_bytes(tmp_path):
    layers = [b'x' * 4096, b'y' * 8192]
    archive_path = tmp_path / 'docker.tar'
    image_id = _write_docker_save_archive(archive_path, layers)
    assert oci_image_size.saved_image_uncompressed_bytes(archive_path, image_id) == 12_288


def test_oci_archive_rejects_unsupported_layer_compression(tmp_path):
    archive_path = tmp_path / 'zstd.tar'
    image_id = _write_oci_archive(archive_path, [b'z' * 1024], 'application/vnd.oci.image.layer.v1.tar+zstd')
    with pytest.raises(ValueError, match='Unsupported layer compression'):
        oci_image_size.saved_image_uncompressed_bytes(archive_path, image_id)


def test_oci_archive_rejects_mismatched_layer_diff_id(tmp_path):
    raw = b'layer-bytes' * 200
    blob = gzip.compress(raw)
    blob_digest = 'sha256:' + hashlib.sha256(blob).hexdigest()
    config = json.dumps({'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + '0' * 64]}}).encode()
    config_digest = 'sha256:' + hashlib.sha256(config).hexdigest()
    manifest = json.dumps({
        'config': {'digest': config_digest, 'size': len(config)},
        'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip',
                    'digest': blob_digest, 'size': len(blob)}],
    }).encode()
    manifest_digest = 'sha256:' + hashlib.sha256(manifest).hexdigest()
    index = json.dumps({'manifests': [{'digest': manifest_digest, 'size': len(manifest)}]}).encode()
    archive_path = tmp_path / 'bad-diff.tar'
    with tarfile.open(archive_path, 'w') as archive:
        _add_tar_bytes(archive, 'index.json', index)
        _add_tar_bytes(archive, 'blobs/sha256/' + manifest_digest.split(':')[1], manifest)
        _add_tar_bytes(archive, 'blobs/sha256/' + config_digest.split(':')[1], config)
        _add_tar_bytes(archive, 'blobs/sha256/' + blob_digest.split(':')[1], blob)
    with pytest.raises(ValueError, match='diff ID mismatch'):
        oci_image_size.saved_image_uncompressed_bytes(archive_path, config_digest)


def test_emit_launch_stack_enforces_ga_budget_and_verified_size_method(tmp_path):
    proof_dir = tmp_path / 'proof'
    lock_digest = candidate_lock.write_lock(proof_dir)
    now = dt.datetime(2026, 11, 24, 18, 0, tzinfo=dt.timezone.utc)
    base = {
        'serverSha': CANDIDATE.server_sha, 'imageDigest': CANDIDATE.server_digest,
        'platformLockDigest': lock_digest, 'observedAt': '2026-11-24T17:55:00Z',
        'stackName': 'honua-gate-ga', 'orchestrator': 'ecs', 'redis': False,
        'defaultImage': 'postgis-only', 'protectionProfile': 'Hardened',
        'publishedAotImage': True, 'imageSizeBytes': 350_000_000,
        'imageSizeMethod': oci_image_size.VERIFIED_UNCOMPRESSED_SIZE_METHOD,
        'installConsoleMinutes': 12.0, **candidate_lock.LAUNCH_STACK_INSTALL,
    }
    (proof_dir / 'launch-stack-proof.json').write_text(json.dumps(base))
    ga_ctx = emitter.EmitContext(proof_dir, CANDIDATE.server_sha, CANDIDATE.server_digest,
                                 lock_digest, now, 'ga')
    receipts = emitter.emit_launch_stack(ga_ctx, tmp_path / 'out-ga')
    aot = next(item for item in receipts if item['row'] == 'cloud-image-aot')
    assert aot['imageSizeBytes'] == 350_000_000
    assert aot['imageSizeMethod'] == oci_image_size.VERIFIED_UNCOMPRESSED_SIZE_METHOD

    (proof_dir / 'launch-stack-proof.json').write_text(json.dumps({**base, 'imageSizeBytes': 350_000_001}))
    with pytest.raises(ValueError, match='GA budget'):
        emitter.emit_launch_stack(ga_ctx, tmp_path / 'out-over')

    (proof_dir / 'launch-stack-proof.json').write_text(json.dumps({**base, 'imageSizeMethod': 'docker-inspect-size'}))
    with pytest.raises(ValueError, match='verified-uncompressed-layer-bytes'):
        emitter.emit_launch_stack(ga_ctx, tmp_path / 'out-method')
