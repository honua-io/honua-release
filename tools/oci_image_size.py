#!/usr/bin/env python3
"""Deterministic uncompressed OCI layer byte measurement for saved container images."""
from __future__ import annotations

import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
from typing import Any, Callable

VERIFIED_UNCOMPRESSED_SIZE_METHOD = 'verified-uncompressed-layer-bytes'
IMAGE_SIZE_BUDGETS = {'rc': 370_000_000, 'ga': 350_000_000}
DIGEST_RE = re.compile(r'^sha256:[a-f0-9]{64}$')
UNCOMPRESSED_LAYER_MEDIA_TYPES = frozenset({
    'application/vnd.oci.image.layer.v1.tar',
    'application/vnd.docker.image.rootfs.diff.tar',
})
DEFAULT_SAVE_TIMEOUT_SECONDS = 180
READ_CHUNK_BYTES = 1024 * 1024


def inspected_platform(inspection: dict) -> dict | None:
    if not inspection.get('Os') or not inspection.get('Architecture'):
        return None
    platform = {'os': inspection['Os'], 'architecture': inspection['Architecture']}
    if inspection.get('Variant'):
        platform['variant'] = inspection['Variant']
    return platform


def _sha256_digest(payload: bytes) -> str:
    return 'sha256:' + hashlib.sha256(payload).hexdigest()


def _oci_blob(archive: tarfile.TarFile, descriptor: dict) -> bytes:
    digest = str(descriptor.get('digest') or '')
    if not DIGEST_RE.fullmatch(digest):
        raise ValueError('Unsupported OCI blob digest')
    member = archive.getmember('blobs/sha256/' + digest.split(':', 1)[1])
    if not member.isfile() or member.size != descriptor.get('size'):
        raise ValueError('OCI blob size or type mismatch')
    extracted = archive.extractfile(member)
    if extracted is None:
        raise ValueError('OCI blob could not be extracted')
    payload = extracted.read()
    if _sha256_digest(payload) != digest:
        raise ValueError('OCI blob checksum mismatch')
    return payload


def _manifest_matches_image(payload: bytes, image_id: str) -> bool:
    manifest = json.loads(payload)
    config_digest = (manifest.get('config') or {}).get('digest')
    return config_digest == image_id or _sha256_digest(payload) == image_id


def _platform_matches(child: dict, platform: dict | None) -> bool:
    child_platform = child.get('platform') or {}
    if child_platform.get('os') in (None, 'unknown'):
        return False
    annotations = child.get('annotations') or {}
    if annotations.get('vnd.docker.reference.type') == 'attestation-manifest':
        return False
    if platform is None:
        return True
    return all(child_platform.get(key) == value for key, value in platform.items())


def _select_index_child(manifest: dict, platform: dict | None) -> dict:
    candidates = [child for child in manifest.get('manifests') or []
                  if _platform_matches(child, platform)]
    if len(candidates) != 1:
        raise ValueError('Saved image index has no unique runnable platform')
    return candidates[0]


def _oci_image_payload(archive: tarfile.TarFile, image_id: str, platform: dict | None) -> bytes:
    index_stream = archive.extractfile('index.json')
    if index_stream is None:
        raise ValueError('OCI archive is missing index.json')
    pending = list(json.load(index_stream).get('manifests') or [])
    while pending:
        payload = _oci_blob(archive, pending.pop())
        manifest = json.loads(payload)
        if 'manifests' in manifest:
            if _sha256_digest(payload) == image_id:
                child = _select_index_child(manifest, platform)
                image_id = child['digest']
                pending = [child]
            else:
                pending.extend(manifest['manifests'])
        elif _manifest_matches_image(payload, image_id):
            return payload
    raise ValueError('OCI archive does not contain the inspected image')


def _image_diff_ids(config: dict, layer_count: int) -> list[str]:
    rootfs = config.get('rootfs') or {}
    diff_ids = rootfs.get('diff_ids') or []
    if rootfs.get('type') != 'layers' or not diff_ids or len(diff_ids) != layer_count:
        raise ValueError('Image config has missing or mismatched layer diff IDs')
    return diff_ids


def _verified_layer_bytes(stream: io.BufferedIOBase | Any, diff_id: str) -> int:
    digest = hashlib.sha256()
    size = 0
    for chunk in iter(lambda: stream.read(READ_CHUNK_BYTES), b''):
        digest.update(chunk)
        size += len(chunk)
    if 'sha256:' + digest.hexdigest() != diff_id:
        raise ValueError('Uncompressed layer diff ID mismatch')
    return size


def _measure_oci_layer(archive: tarfile.TarFile, layer: dict, diff_id: str) -> int:
    compressed = io.BytesIO(_oci_blob(archive, layer))
    media_type = str(layer.get('mediaType') or '')
    if media_type.endswith(('+gzip', '.gzip')):
        with gzip.GzipFile(fileobj=compressed) as stream:
            return _verified_layer_bytes(stream, diff_id)
    if media_type in UNCOMPRESSED_LAYER_MEDIA_TYPES:
        return _verified_layer_bytes(compressed, diff_id)
    raise ValueError('Unsupported layer compression for uncompressed measurement')


def _uncompressed_oci_bytes(archive: tarfile.TarFile, payload: bytes) -> int:
    manifest = json.loads(payload)
    config = json.loads(_oci_blob(archive, manifest['config']))
    layers = manifest.get('layers') or []
    diff_ids = _image_diff_ids(config, len(layers))
    return sum(_measure_oci_layer(archive, layer, diff_id) for layer, diff_id in zip(layers, diff_ids))


def _uncompressed_docker_save_bytes(archive: tarfile.TarFile, image_id: str) -> int:
    manifest_stream = archive.extractfile('manifest.json')
    if manifest_stream is None:
        raise ValueError('Saved archive is missing manifest.json')
    for manifest in json.load(manifest_stream):
        config_stream = archive.extractfile(manifest['Config'])
        if config_stream is None:
            continue
        payload = config_stream.read()
        if _sha256_digest(payload) != image_id:
            continue
        layers = manifest.get('Layers') or []
        diff_ids = _image_diff_ids(json.loads(payload), len(layers))
        return sum(_verified_layer_bytes(archive.extractfile(layer), diff_id)
                   for layer, diff_id in zip(layers, diff_ids))
    raise ValueError('Saved archive does not contain the inspected image')


def saved_image_uncompressed_bytes(
    archive_path: Path, image_id: str, platform: dict | None = None,
) -> int:
    if not DIGEST_RE.fullmatch(str(image_id or '')):
        raise ValueError('Inspected image Id must be a sha256 digest')
    with tarfile.open(archive_path) as archive:
        if 'index.json' in archive.getnames():
            payload = _oci_image_payload(archive, image_id, platform)
            return _uncompressed_oci_bytes(archive, payload)
        return _uncompressed_docker_save_bytes(archive, image_id)


def measure_uncompressed_image_bytes(
    image_ref: str, image_doc: dict, runner: Callable[..., Any] = subprocess.run,
) -> int:
    image_id = str(image_doc.get('Id') or '')
    if not DIGEST_RE.fullmatch(image_id):
        raise ValueError('Inspected image Id must be a sha256 digest')
    platform = inspected_platform(image_doc)
    with tempfile.TemporaryDirectory(prefix='honua-image-size-') as directory:
        archive_path = Path(directory) / 'image.tar'
        result = runner(
            ['docker', 'image', 'save', '--output', str(archive_path), image_ref],
            capture_output=True, text=True, timeout=DEFAULT_SAVE_TIMEOUT_SECONDS, check=False,
        )
        if result.returncode != 0:
            raise ValueError(f'docker image save failed with exit code {result.returncode}')
        return saved_image_uncompressed_bytes(archive_path, image_id, platform)
