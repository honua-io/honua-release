#!/usr/bin/env python3
"""Prove that the package a gate installs is the customer package with only the installer's own gate changes.

The gate never installs the customer template itself. The installer's scripts, at the candidate's installer commit,
turn the published customer template into the qualification template again; the published one has to be equal.
"""
from __future__ import annotations

import argparse
from importlib import util
import json
from pathlib import Path
import sys
from types import ModuleType

from candidate_prefix import QUALIFICATION_SUFFIX
from cfn_template import parse_template_body
from installer_package import ENTRY_TEMPLATE, PACKAGE_MANIFEST, PackageError, require_same_files
from live_failure_suite.fault_agent import kill_access

SCRIPTS = Path('aws/scripts')
# The values under Mappings.Published that name the package's own prefix.
PREFIXED = (('Watchdog', 'Url'), ('Console', 'Url'), ('ConnectionRole', 'TemplateUrl'))
SHOWN_DIFFERENCES = 10


def _script(harness: Path, filename: str) -> ModuleType:
    name = Path(filename).stem.replace('-', '_')
    spec = util.spec_from_file_location(name, harness / SCRIPTS / filename)
    module = util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _version(manifest: bytes) -> str:
    version = json.loads(manifest).get('version')
    if not isinstance(version, str) or not version:
        raise PackageError(f'{PACKAGE_MANIFEST} names no version')
    return version


def _rebind(template: dict, version: str) -> None:
    """Point a template bound to the customer package at the qualification copy of the same version."""
    published = template['Mappings']['Published']
    if published['Release']['Version'] != version:
        raise PackageError(f'the customer template is not bound to version {version}')
    published['Release']['Version'] = version + QUALIFICATION_SUFFIX
    for group, key in PREFIXED:
        url = published[group][key]
        if url.count(f'/{version}/') != 1:
            raise PackageError(f'the customer template takes Mappings.Published.{group}.{key} from another package')
        published[group][key] = url.replace(f'/{version}/', f'/{version}{QUALIFICATION_SUFFIX}/')


def derived_template(customer: str, version: str, harness: Path) -> dict:
    template = json.loads(_script(harness, 'qualification_package.py').prepare_qualification_template(customer))
    _rebind(template, version)
    return json.loads(_script(harness, 'qualification-faults.py').add(json.dumps(template)))


def _parts(template: dict) -> dict[str, str]:
    """Each named part of each section as canonical JSON, in which 1, 1.0 and true stay different."""
    return {f'{section}.{name}' if name else section: json.dumps(value, sort_keys=True)
            for section, content in template.items()
            for name, value in (content.items() if isinstance(content, dict) else [('', content)])}


def differences(expected: dict, actual: dict) -> list[str]:
    ours, theirs = _parts(expected), _parts(actual)
    return sorted(name for name in ours.keys() | theirs.keys() if ours.get(name) != theirs.get(name))


def verify(customer: Path, qualification: Path, harness: Path) -> None:
    manifests = [(package / PACKAGE_MANIFEST).read_bytes() for package in (customer, qualification)]
    require_same_files(*manifests)
    version, qualification_version = map(_version, manifests)
    if qualification_version != version + QUALIFICATION_SUFFIX:
        raise PackageError(f'the qualification package is version {qualification_version}, '
                           f'not {version}{QUALIFICATION_SUFFIX}')
    customer_template = (customer / ENTRY_TEMPLATE).read_text(encoding='utf-8')
    access = kill_access(parse_template_body(customer_template))
    if access:
        raise PackageError(f'the customer template carries what only a gate install may have: {"; ".join(access)}')
    expected = derived_template(customer_template, version, harness)
    published = parse_template_body((qualification / ENTRY_TEMPLATE).read_text(encoding='utf-8'))
    found = differences(expected, published)
    if found:
        raise PackageError('the qualification template is not the customer template with the gate changes: '
                           f'{len(found)} parts differ, among them {", ".join(found[:SHOWN_DIFFERENCES])}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--package', type=Path, required=True, help='the verified customer package files')
    parser.add_argument('--qualification-package', type=Path, required=True,
                        help='the verified qualification package files')
    parser.add_argument('--harness', type=Path, required=True, help="a checkout of the installer at the lock's commit")
    args = parser.parse_args(argv)
    try:
        verify(args.package, args.qualification_package, args.harness)
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as error:
        print(f'::error::qualification package: {type(error).__name__}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
