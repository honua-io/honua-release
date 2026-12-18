#!/usr/bin/env python3
"""Release promise v2 receipts for the fresh-install rows a candidate round measures.

`lock` regenerates the qualification lock from the checked-out manifest and refuses any bytes whose
sha256 is not the dispatched candidate ID. `observed` records the identities the round's install
actually used: the candidate installer package, once the template body CloudFormation returns for the
stack is that package's entry template. Each row command turns one producer's own result file into that row's receipt; a
missing or unreadable result is an executed row with every check failed, never a pass.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
from http import HTTPStatus
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Callable, NamedTuple

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import installer_package  # noqa: E402
import release_promise_v2 as promise  # noqa: E402
from kept_gate_receipt import ensure_lock  # noqa: E402

INSTALL_CHECKS = ('create-complete', 'redis-off', 'hardened-profile', 'running-image-digest',
                  'image-size-budget', 'https-ready', 'healthy-ten-minutes-after-ready')
HEALTH_SETTLE_SECONDS = 600
RUNS_ITSELF_ROWS = ('operates-1', 'operates-2', 'operates-3', 'operates-4', 'operates-5', 'operates-6',
                    'operates-9', 'operates-10', 'operates-11', 'operates-12-notify')


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def read_json(path: Path) -> dict | None:
    try:
        document = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def regenerate_lock(manifest: Path, candidate_id: str, out: Path) -> dict:
    out.parent.mkdir(parents=True, exist_ok=True)
    ensure_lock(out, manifest)
    lock_bytes = out.read_bytes()
    if promise.candidate_id(lock_bytes) != candidate_id:
        raise ValueError('the checked-out manifest does not regenerate the dispatched candidate lock')
    candidate = promise.Candidate.from_lock(lock_bytes)
    return {'candidate_id': candidate.id, 'server_sha': candidate.server_sha or '',
            'server_digest': candidate.identities['serverDigest'] or '',
            'installer_sha': candidate.identities['installerSha'] or ''}


def deployed_template_sha256(get_template: dict) -> str:
    """The hash of the template body the stack was created from, as CloudFormation returns it.

    The CLI returns a JSON template as an object, so a JSON body is hashed in its canonical form:
    sorted keys, no insignificant whitespace, UTF-8.
    """
    body = get_template.get('TemplateBody')
    if isinstance(body, dict) and body:
        body = json.dumps(body, sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    if not isinstance(body, str) or not body:
        raise ValueError('the stack returned no original template body')
    return 'sha256:' + hashlib.sha256(body.encode('utf-8')).hexdigest()


class InstalledFrom(NamedTuple):
    """What the round installed the stack from: verified package directories and installer commit."""
    package: Path
    installer_sha: str
    qualification_package: Path | None = None


class Measured(NamedTuple):
    """One row's observed identities and its (total, failed) checks."""
    observed: dict
    checks: tuple[int, int]


def _json_document(content: bytes) -> object:
    try:
        return json.loads(content)
    except ValueError:
        return None


def _canonical_json(document: object) -> str:
    """Type-preserving JSON text: true and 1, or 1 and 1.0, stay different."""
    return json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def packaged_template_sha256(get_template: dict, package_template: bytes) -> str:
    """The package template's sha256, once the stack's original template body is that file.

    CloudFormation returns a YAML body as the submitted string and a JSON body as an object, so a string
    must be byte-equal to the file and an object equal to the file parsed as JSON.
    """
    body = get_template.get('TemplateBody')
    if isinstance(body, str) and body:
        installed = body.encode('utf-8') == package_template
    elif isinstance(body, dict) and body:
        installed = _canonical_json(_json_document(package_template)) == _canonical_json(body)
    else:
        raise ValueError('the stack returned no original template body')
    if not installed:
        raise ValueError('the stack was not created from the candidate installer package template')
    return installer_package.sha256_digest(package_template)


def observed_identities(install: dict, deployed_template: dict, source: InstalledFrom) -> dict:
    package_template = (source.package / installer_package.ENTRY_TEMPLATE).read_bytes()
    package_manifest = (source.package / installer_package.PACKAGE_MANIFEST).read_bytes()
    console_sha = installer_package.packaged_console_sha256(package_manifest)
    if source.qualification_package is None:
        return {'serverDigest': install['imageDigest'], 'installerSha': source.installer_sha,
                'templateSha256': packaged_template_sha256(deployed_template, package_template),
                'consoleBundleSha256': console_sha}
    qual_template = (source.qualification_package / installer_package.ENTRY_TEMPLATE).read_bytes()
    qual_manifest = (source.qualification_package / installer_package.PACKAGE_MANIFEST).read_bytes()
    qual_sha = packaged_template_sha256(deployed_template, qual_template)
    customer_sha = installer_package.sha256_digest(package_template)
    if qual_sha == customer_sha:
        raise ValueError('qualification template must differ from the customer installer package template')
    if installer_package.packaged_console_sha256(qual_manifest) != console_sha:
        raise ValueError('qualification package console.zip differs from the customer installer package')
    return {'serverDigest': install['imageDigest'], 'installerSha': source.installer_sha,
            'templateSha256': customer_sha, 'qualificationTemplateSha256': qual_sha,
            'consoleBundleSha256': console_sha}


def runs_itself_observed(proof: dict | None) -> dict:
    """Runs-Itself installs its own stacks, so only its own proof says what they ran."""
    proof = proof or {}
    recorded = {'serverDigest': proof.get('imageDigest'), 'installerSha': proof.get('harnessSha'),
                'templateSha256': proof.get('templateSha256'),
                'qualificationTemplateSha256': proof.get('qualificationTemplateSha256')}
    return {name: value for name, value in recorded.items() if isinstance(value, str)}


def receipt(row: str, lock_bytes: bytes, measured: Measured) -> dict:
    observed, (total, failed) = measured
    observes = next(item['observes'] for item in promise.load_contract()['rows'] if item['id'] == row)
    return {'schema': promise.RECEIPT_SCHEMA, 'row': row, 'candidateId': promise.candidate_id(lock_bytes),
            'executed': True, 'checks': {'total': total, 'failed': failed},
            'status': 'pass' if total > 0 and failed == 0 else 'fail', 'observedAt': utc_now(),
            'observed': {name: observed[name] for name in observes if name in observed}}


def install_checks(install: dict | None, healthy: Callable[[], bool]) -> tuple[int, int]:
    """Deployment fails closed on the first six checks, so install facts exist only when all six held."""
    total = len(INSTALL_CHECKS)
    if install is None:
        return total, total
    return total, 0 if healthy() else 1


def settled_health(install: dict, probe: Callable[[str], int], sleep: Callable[[float], None] = time.sleep) -> bool:
    ready_at = dt.datetime.fromisoformat(install['observedAt'].replace('Z', '+00:00'))
    remaining = HEALTH_SETTLE_SECONDS - (dt.datetime.now(dt.timezone.utc) - ready_at).total_seconds()
    if remaining > 0:
        sleep(remaining)
    return probe(install['stackUrl'].rstrip('/') + '/healthz/ready') == HTTPStatus.OK


def journey_checks(result: dict | None) -> tuple[int, int]:
    if result is None or result.get('executed') is not True:
        return 1, 1
    expected = result.get('expectedCheckCount')
    if type(expected) is not int or expected <= 0:
        return 1, 1
    passed = len(set(result.get('checks') or []))
    return expected, 0 if result.get('passed') is True and passed == expected else max(1, expected - passed)


def counted_checks(result: dict | None) -> tuple[int, int]:
    checks = (result or {}).get('checks') or {}
    total, failed = checks.get('total'), checks.get('failed')
    if type(total) is not int or type(failed) is not int or total <= 0 or not 0 <= failed <= total:
        return 1, 1
    return total, failed


def runs_itself_checks(proof: dict | None) -> tuple[int, int]:
    rows = (proof or {}).get('rows')
    if not isinstance(rows, dict):
        return len(RUNS_ITSELF_ROWS), len(RUNS_ITSELF_ROWS)
    passed = [row for row in RUNS_ITSELF_ROWS if isinstance(rows.get(row), dict) and rows[row].get('status') == 'PASS']
    return len(RUNS_ITSELF_ROWS), len(RUNS_ITSELF_ROWS) - len(passed)


def _http_status(url: str) -> int:
    import requests
    try:
        return requests.get(url, timeout=30, allow_redirects=False).status_code
    except requests.RequestException:
        return 0


def _row_checks(args: argparse.Namespace) -> tuple[int, int]:
    result = read_json(args.result) if args.result else None
    if args.row == 'install':
        return install_checks(result, lambda: settled_health(result, _http_status))
    if args.row == 'journey-installed':
        return journey_checks(result)
    if args.row == 'runs-itself':
        return runs_itself_checks(result)
    return counted_checks(result)


def _row_observed(args: argparse.Namespace) -> dict:
    if args.row == 'runs-itself':
        return runs_itself_observed(read_json(args.result) if args.result else None)
    return (read_json(args.observed) if args.observed else None) or {}


def _write(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def _outputs(values: dict) -> None:
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
        stream.writelines(f'{name}={value}\n' for name, value in values.items())


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest='command', required=True)
    lock = commands.add_parser('lock')
    lock.add_argument('--manifest', type=Path, required=True)
    lock.add_argument('--candidate-id', required=True)
    lock.add_argument('--out', type=Path, required=True)
    observed = commands.add_parser('observed')
    for name in ('--install', '--deployed-template', '--out'):
        observed.add_argument(name, type=Path, required=True)
    observed.add_argument('--package', type=Path, required=True,
                          help='the directory tools/installer_package.py wrote the verified package files to')
    observed.add_argument('--qualification-package', type=Path,
                          help='the directory tools/installer_package.py --kind qualification wrote to')
    observed.add_argument('--installer-sha', required=True)
    row = commands.add_parser('row')
    row.add_argument('row', choices=('install', 'journey-installed', 'clients-through-waf', 'live-regression',
                                     'runs-itself'))
    row.add_argument('--result', type=Path, help="the producer's own result file (for live-regression its "
                     "live-round.json summary); absent when the producer job did not succeed")
    for name in ('--lock', '--out'):
        row.add_argument(name, type=Path, required=True)
    row.add_argument('--observed', type=Path, help="the round install's observed.json (not for runs-itself)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.command == 'lock':
            _outputs(regenerate_lock(args.manifest, args.candidate_id, args.out))
        elif args.command == 'observed':
            identities = observed_identities(json.loads(args.install.read_text(encoding='utf-8')),
                                             json.loads(args.deployed_template.read_text(encoding='utf-8')),
                                             InstalledFrom(args.package, args.installer_sha,
                                                           args.qualification_package))
            _write(args.out, identities)
        else:
            document = receipt(args.row, args.lock.read_bytes(), Measured(_row_observed(args), _row_checks(args)))
            _write(args.out / f'{args.row}.json', document)
            print(f"{args.row}: {document['checks']['total']} checks, {document['checks']['failed']} failed")
    except (OSError, ValueError, KeyError) as error:
        print(f'::error::round receipts {args.command}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
