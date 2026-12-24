"""The candidate lock a producer keeps beside its proof, and the install facts that agree with it."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import generate_platform_lock

INSTALLER_SHA = 'f' * 40
TEMPLATE_SHA256 = 'sha256:' + 'd' * 64


def _package(version: str, digit: str) -> dict:
    return {'url': f'https://packages.example.test/{version}/', 'manifestSha256': 'sha256:' + digit * 64,
            'templateSha256': 'sha256:' + digit * 64}


def lock_bytes(template_sha256: str = TEMPLATE_SHA256) -> bytes:
    """The installer entry the real generator writes for a manifest with these pins."""
    manifest = {'installer': {'sha': INSTALLER_SHA, 'package': _package('1', 'a'), 'qualificationPackage': {
        **_package('1-qualification', 'b'), 'templateSha256': template_sha256}}}
    lock, refusals = {}, []
    generate_platform_lock._installer(manifest, lock, lambda message, _: refusals.append(message))
    assert not refusals, refusals
    return json.dumps(lock).encode()


LOCK_DIGEST = 'sha256:' + hashlib.sha256(lock_bytes()).hexdigest()
LAUNCH_STACK_INSTALL = {'installerSha': INSTALLER_SHA, 'qualificationTemplateSha256': TEMPLATE_SHA256}
RUNS_ITSELF_INSTALL = {'harnessSha': INSTALLER_SHA, 'qualificationTemplateSha256': TEMPLATE_SHA256}


def write_package(directory: Path, template: dict) -> str:
    """Write a qualification package holding the template and return its template hash."""
    body = json.dumps(template).encode()
    directory.mkdir()
    (directory / 'deploy.yaml').write_bytes(body)
    return 'sha256:' + hashlib.sha256(body).hexdigest()


def write_lock(proof_dir: Path, template_sha256: str = TEMPLATE_SHA256) -> str:
    """Write the lock and return the digest a gate is asked for."""
    content = lock_bytes(template_sha256)
    proof_dir.mkdir(exist_ok=True)
    (proof_dir / 'platform-lock.json').write_bytes(content)
    return 'sha256:' + hashlib.sha256(content).hexdigest()
