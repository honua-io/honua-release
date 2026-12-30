#!/usr/bin/env python3
"""Fetch the candidate installer package's entry template and verify it against the manifest pins.

The candidate freeze publishes the installer package under a candidate prefix and pins its
`manifest.json` and `deploy.yaml` digests in `platform-manifest.yaml` `installer.package`. A stack
installs from the candidate only through bytes that match both pins; while any pin is pending this
refuses before the first network call, so no stack is installed from anything else.

A gate passes its own server image to every install, so only a comparison shows which image a customer
gets: the one the entry template pins must be the candidate's server digest in a listed repository.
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

import yaml

from candidate_prefix import (
    PENDING, UNBOUND_PACKAGE_VALUES, is_candidate_prefix, package_collisions, qualification_url,
)
from cfn_template import parse_template_body

PACKAGE_PINS = ('url', 'manifestSha256', 'templateSha256')
PACKAGE_SECTIONS = {'customer': 'package', 'qualification': 'qualificationPackage'}
ENTRY_TEMPLATE = 'deploy.yaml'
PACKAGE_MANIFEST = 'manifest.json'
CONSOLE_ARCHIVE = 'console.zip'
FETCH_TIMEOUT_SECONDS = 60
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
DOWNLOAD_CHUNK_BYTES = 65536
DIGEST_RE = re.compile(r'sha256:[0-9a-f]{64}')
HEX_DIGEST_RE = re.compile(r'[0-9a-f]{64}')
SERVER_IMAGE_PIN = 'Mappings.Published.Server.Image'
SERVER_IMAGE_OVERRIDE = 'Parameters.ServerImageUri.Default'
SERVER_REPOSITORIES = frozenset({'ghcr.io/honua-io/honua-server'})
PINNED_IMAGE_RE = re.compile(r'(?P<repository>[^\s@]+?)(?::\w[\w.-]*)?@(?P<digest>sha256:[0-9a-f]{64})')

Fetch = Callable[[str], bytes]


class PackageError(ValueError):
    """The candidate installer package is unpublished, unreachable or not the pinned bytes."""


def _section_label(kind: str) -> tuple[str, str]:
    section = PACKAGE_SECTIONS.get(kind)
    if section is None:
        raise PackageError(f'unknown installer package kind: {kind!r}')
    return section, f'installer.{section}'


def _check_pair(installer: dict) -> None:
    """Two distinct packages of one publishing run: pins copied from two runs name unrelated prefixes."""
    customer, qualification = (installer.get(section) for section in PACKAGE_SECTIONS.values())
    for key in package_collisions(customer, qualification):
        raise PackageError(f'installer.qualificationPackage.{key} must differ from installer.package.{key}')
    if not (isinstance(customer, dict) and isinstance(qualification, dict)):
        return
    urls = customer.get('url'), qualification.get('url')
    if not any(url in UNBOUND_PACKAGE_VALUES for url in urls) and qualification_url(str(urls[0])) != urls[1]:
        raise PackageError('installer.qualificationPackage.url must be the qualification copy of installer.package.url')


def published_package(manifest: dict, kind: str = 'customer') -> dict:
    """The installer package pins for `kind`, refused while the candidate freeze has not published them."""
    section, label = _section_label(kind)
    installer = manifest.get('installer') if isinstance(manifest.get('installer'), dict) else {}
    package = installer.get(section) if isinstance(installer.get(section), dict) else {}
    pending = [name for name in PACKAGE_PINS if package.get(name) in (None, '', PENDING)]
    if pending:
        noun = 'installer package' if kind == 'customer' else 'qualification installer package'
        raise PackageError(f'the candidate freeze has not published the {noun} ({label} '
                           f'{", ".join(pending)} pending), so no stack can be installed from the candidate')
    if not is_candidate_prefix(package['url']):
        raise PackageError(f'{label}.url must be a candidate prefix: https, ending in /, with no '
                           'user information, query or fragment')
    for name in ('manifestSha256', 'templateSha256'):
        if not DIGEST_RE.fullmatch(str(package[name])):
            raise PackageError(f'{label}.{name} must be sha256:<64 hex>')
    _check_pair(installer)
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


def require_same_files(customer_manifest: bytes, qualification_manifest: bytes) -> None:
    """Only the entry template may differ between the two packages."""
    customer, qualification = map(manifest_digests, (customer_manifest, qualification_manifest))
    differing = sorted(name for name in customer.keys() | qualification.keys()
                       if name != ENTRY_TEMPLATE and customer.get(name) != qualification.get(name))
    if differing:
        raise PackageError(f'qualification package {", ".join(differing)} differs from the customer installer package')


def verified_package(package: dict, fetch: Fetch, label: str = 'installer.package') -> dict[str, bytes]:
    """The package manifest and entry template, each proven to be the pinned bytes."""
    manifest_bytes = fetch(package['url'] + PACKAGE_MANIFEST)
    if sha256_digest(manifest_bytes) != package['manifestSha256']:
        raise PackageError(f'{PACKAGE_MANIFEST} does not match {label}.manifestSha256')
    if 'sha256:' + str(manifest_digests(manifest_bytes).get(ENTRY_TEMPLATE)) != package['templateSha256']:
        raise PackageError(f'{PACKAGE_MANIFEST} does not record {label}.templateSha256 for {ENTRY_TEMPLATE}')
    template_bytes = fetch(package['url'] + ENTRY_TEMPLATE)
    if sha256_digest(template_bytes) != package['templateSha256']:
        raise PackageError(f'{ENTRY_TEMPLATE} does not match {label}.templateSha256')
    return {PACKAGE_MANIFEST: manifest_bytes, ENTRY_TEMPLATE: template_bytes}


def candidate_server_digest(manifest: dict) -> str:
    """The server index digest the candidate lock takes from the manifest."""
    components = manifest.get('components')
    server = components.get('honua-server') if isinstance(components, dict) else None
    digest = server.get('digest') if isinstance(server, dict) else None
    if not DIGEST_RE.fullmatch(str(digest)):
        raise PackageError('components.honua-server.digest must be sha256:<64 hex>')
    return digest


def _template_value(template: dict, path: str) -> object:
    value: object = template
    for key in path.split('.'):
        value = value.get(key) if isinstance(value, dict) else None
    return value


def require_server_image(template: bytes, server_digest: str, label: str) -> None:
    """Refuse a package whose entry template installs another server than `server_digest`."""
    document = parse_template_body(template.decode('utf-8'))
    if _template_value(document, SERVER_IMAGE_OVERRIDE) not in (None, ''):
        raise PackageError(f'{label} {ENTRY_TEMPLATE} {SERVER_IMAGE_OVERRIDE} must be empty, because it replaces '
                           f'{SERVER_IMAGE_PIN}')
    image = _template_value(document, SERVER_IMAGE_PIN)
    pinned = PINNED_IMAGE_RE.fullmatch(image) if isinstance(image, str) else None
    if pinned is None:
        raise PackageError(f'{label} {ENTRY_TEMPLATE} {SERVER_IMAGE_PIN} must be <repository>@sha256:<64 hex>, '
                           f'not {image!r}')
    if pinned['repository'] not in SERVER_REPOSITORIES:
        raise PackageError(f'{label} {ENTRY_TEMPLATE} {SERVER_IMAGE_PIN} pulls from {pinned["repository"]}, '
                           f'not from {", ".join(sorted(SERVER_REPOSITORIES))}')
    if pinned['digest'] != server_digest:
        raise PackageError(f'{label} {ENTRY_TEMPLATE} {SERVER_IMAGE_PIN} is {pinned["digest"]}, '
                           f'but the candidate server is {server_digest}')


def _read_bounded_response(response, url: str, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise PackageError(f'{url} exceeds maximum download size of {max_bytes} bytes')
        chunks.append(chunk)
    return b''.join(chunks)


def _read_ok_response(response, url: str, max_bytes: int) -> bytes:
    try:
        if response.status_code != HTTPStatus.OK:
            raise PackageError(f'{url} answered HTTP {response.status_code}')
        return _read_bounded_response(response, url, max_bytes)
    finally:
        close = getattr(response, 'close', None)
        if callable(close):
            close()


def anonymous_https_get(url: str, max_bytes: int = MAX_PACKAGE_BYTES) -> bytes:
    """GET without credentials: no netrc, no proxy or CA settings from the environment, no redirects."""
    import requests
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.get(url, timeout=FETCH_TIMEOUT_SECONDS, allow_redirects=False, stream=True)
            return _read_ok_response(response, url, max_bytes)
        except requests.RequestException as error:
            raise PackageError(f'{url} is unreachable: {type(error).__name__}') from None


def _write_files(files: dict[str, bytes], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (out / name).write_bytes(content)


def fetch_package(manifest_path: Path, out: Path, fetch: Fetch) -> str:
    """Write the verified customer package files to `out` and return the entry template URL."""
    return fetch_qualification_or_customer(manifest_path, out, ('customer', fetch))


def fetch_qualification_or_customer(manifest_path: Path, out: Path, target: tuple[str, Fetch]) -> str:
    """Write the verified package files for `kind` to `out` and return the entry template URL."""
    kind, fetch = target
    _, label = _section_label(kind)
    manifest = yaml.safe_load(manifest_path.read_text(encoding='utf-8')) or {}
    package = published_package(manifest, kind)
    server_digest = candidate_server_digest(manifest)
    files = verified_package(package, fetch, label)
    require_server_image(files[ENTRY_TEMPLATE], server_digest, label)
    _write_files(files, out)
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
    parser.add_argument('--kind', choices=tuple(PACKAGE_SECTIONS), default='customer',
                        help='which installer package to verify: customer or qualification')
    args = parser.parse_args(argv)
    try:
        _report(fetch_qualification_or_customer(args.manifest, args.out, (args.kind, fetch)))
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f'::error::installer package: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
