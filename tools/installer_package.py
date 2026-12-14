#!/usr/bin/env python3
"""Fetch the candidate installer package's entry template and verify it against the manifest pins.

The candidate freeze publishes the installer package under a candidate prefix and pins its
`manifest.json` and `deploy.yaml` digests in `platform-manifest.yaml` `installer.package`. A stack
installs from the candidate only through bytes that match both pins; while any pin is pending this
refuses before the first network call, so no stack is installed from anything else.
"""
from __future__ import annotations

import argparse
import hashlib
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import sys
from typing import Callable
from urllib.parse import urlsplit

import yaml

PENDING = 'pending'
PACKAGE_PINS = ('url', 'manifestSha256', 'templateSha256')
ENTRY_TEMPLATE = 'deploy.yaml'
PACKAGE_MANIFEST = 'manifest.json'
CONSOLE_ARCHIVE = 'console.zip'
FETCH_TIMEOUT_SECONDS = 60
DIGEST_RE = re.compile(r'sha256:[0-9a-f]{64}')
HEX_DIGEST_RE = re.compile(r'[0-9a-f]{64}')

Fetch = Callable[[str], bytes]


class PackageError(ValueError):
    """The candidate installer package is unpublished, unreachable or not the pinned bytes."""


def is_candidate_prefix(url: object) -> bool:
    """An https prefix ending in / that carries no credentials, query or fragment to send or log."""
    if not isinstance(url, str) or any(character.isspace() for character in url):
        return False
    parts = urlsplit(url)
    return (parts.scheme == 'https' and bool(parts.hostname) and '@' not in parts.netloc
            and parts.path.endswith('/') and not parts.query and not parts.fragment and '#' not in url)


def published_package(manifest: dict) -> dict:
    """The `installer.package` pins, refused while the candidate freeze has not published them."""
    installer = manifest.get('installer') if isinstance(manifest.get('installer'), dict) else {}
    package = installer.get('package') if isinstance(installer.get('package'), dict) else {}
    pending = [name for name in PACKAGE_PINS if package.get(name) in (None, '', PENDING)]
    if pending:
        raise PackageError('the candidate freeze has not published the installer package (installer.package '
                           f'{", ".join(pending)} pending), so no stack can be installed from the candidate')
    if not is_candidate_prefix(package['url']):
        raise PackageError('installer.package.url must be a candidate prefix: https, ending in /, with no '
                           'user information, query or fragment')
    for name in ('manifestSha256', 'templateSha256'):
        if not DIGEST_RE.fullmatch(str(package[name])):
            raise PackageError(f'installer.package.{name} must be sha256:<64 hex>')
    return package


def sha256_digest(content: bytes) -> str:
    return 'sha256:' + hashlib.sha256(content).hexdigest()


def manifest_digests(manifest_bytes: bytes) -> dict:
    """The package manifest's per-file sha256 map: plain hex, keyed by the file name under the prefix."""
    try:
        digests = json.loads(manifest_bytes).get('sha256')
    except (ValueError, AttributeError):
        digests = None
    if not isinstance(digests, dict):
        raise PackageError(f'{PACKAGE_MANIFEST} must be a JSON object with a sha256 map')
    return digests


def packaged_console_sha256(manifest_bytes: bytes) -> str:
    """The Console bundle the package carries, as its manifest records it."""
    digest = manifest_digests(manifest_bytes).get(CONSOLE_ARCHIVE)
    if not HEX_DIGEST_RE.fullmatch(str(digest or '')):
        raise PackageError(f'the installer package records no {CONSOLE_ARCHIVE} digest')
    return 'sha256:' + digest


def verified_package(package: dict, fetch: Fetch) -> dict[str, bytes]:
    """The package manifest and entry template, each proven to be the pinned bytes."""
    manifest_bytes = fetch(package['url'] + PACKAGE_MANIFEST)
    if sha256_digest(manifest_bytes) != package['manifestSha256']:
        raise PackageError(f'{PACKAGE_MANIFEST} does not match installer.package.manifestSha256')
    if 'sha256:' + str(manifest_digests(manifest_bytes).get(ENTRY_TEMPLATE)) != package['templateSha256']:
        raise PackageError(f'{PACKAGE_MANIFEST} does not record installer.package.templateSha256 for {ENTRY_TEMPLATE}')
    template_bytes = fetch(package['url'] + ENTRY_TEMPLATE)
    if sha256_digest(template_bytes) != package['templateSha256']:
        raise PackageError(f'{ENTRY_TEMPLATE} does not match installer.package.templateSha256')
    return {PACKAGE_MANIFEST: manifest_bytes, ENTRY_TEMPLATE: template_bytes}


def anonymous_https_get(url: str) -> bytes:
    """GET without credentials: no netrc, no proxy or CA settings from the environment, no redirects."""
    import requests
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.get(url, timeout=FETCH_TIMEOUT_SECONDS, allow_redirects=False)
        except requests.RequestException as error:
            raise PackageError(f'{url} is unreachable: {type(error).__name__}') from None
    if response.status_code != HTTPStatus.OK:
        raise PackageError(f'{url} answered HTTP {response.status_code}')
    return response.content


def fetch_package(manifest_path: Path, out: Path, fetch: Fetch) -> str:
    """Write the verified package files to `out` and return the entry template URL."""
    package = published_package(yaml.safe_load(manifest_path.read_text(encoding='utf-8')) or {})
    files = verified_package(package, fetch)
    out.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (out / name).write_bytes(content)
    return package['url'] + ENTRY_TEMPLATE


def _report(template_url: str) -> None:
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a', encoding='utf-8') as stream:
            stream.write(f'template_url={template_url}\n')
    print(template_url)


def main(argv: list[str] | None = None, fetch: Fetch = anonymous_https_get) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        _report(fetch_package(args.manifest, args.out, fetch))
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f'::error::installer package: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
