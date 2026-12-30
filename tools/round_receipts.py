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
sys.path.insert(0, str(TOOLS_DIR.parent / 'certification'))

import installer_package  # noqa: E402
import release_promise_v2 as promise  # noqa: E402
from emit_live_promise_receipts import RC_IMAGE_SIZE_BUDGET  # noqa: E402
from execution_order import instant  # noqa: E402
from kept_gate_receipt import ensure_lock  # noqa: E402
from launch_stack_https import default_https_transport, load_console_bundle, verify_console_bundle  # noqa: E402
from promise_receipt import Measured, verified_receipt, write_json, write_receipt  # noqa: E402

INSTALL_CHECKS = ('create-complete', 'redis-off', 'hardened-profile', 'running-image-digest',
                  'image-size-budget', 'https-ready', 'healthy-ten-minutes-after-ready')
HEALTH_SETTLE_SECONDS = 600
# What the row's criterion asks of the journey, however many checks the journey itself declares.
JOURNEY_STEPS = ('sign-in', 'import', 'import-report', 'publish', 'style', 'map-publication', 'tiles',
                 'ogc-api-features', 'wfs', 'wms', 'api-key', 'mcp', 'approve-proposal', 'delete', 'sign-out',
                 'zero-errors')
RUNS_ITSELF_ROWS = ('operates-1', 'operates-2', 'operates-3', 'operates-4', 'operates-5', 'operates-6',
                    'operates-9', 'operates-10', 'operates-11', 'operates-12-notify')
WAF_SCHEMA = 'honua.clients-through-waf-result/v1'
WAF_READERS = ('gdal', 'pyqgis', 'python-requests', 'python-sdk', 'node-js-sdk', 'node-mcp')
LIVE_ROUND_SCHEMA = 'honua.live-round-result/v1'
LIVE_ROUND_OUTCOMES = ('passed', 'failed', 'skipped', 'xfailed', 'missing')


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
    return {'candidate_id': candidate.id, 'geospatial_grpc_sha': source_revision(lock_bytes, 'geospatial-grpc'),
            'console_sha': source_revision(lock_bytes, 'honua-console'), 'server_sha': candidate.server_sha or '',
            'server_digest': candidate.identities['serverDigest'] or '',
            'installer_sha': candidate.identities['installerSha'] or ''}


def source_revision(lock_bytes: bytes, component: str) -> str:
    return json.loads(lock_bytes)['components'][component]['source']['revision']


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
    https_request: Callable[..., dict] | None = None
    fetch_package: Callable[[str], bytes] | None = None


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


def _observed_console_sha256(install: dict, source: InstalledFrom, package_files: tuple[bytes, bytes]) -> str:
    package_template, package_manifest = package_files
    expected = installer_package.packaged_console_sha256(package_manifest)
    origin = install.get('stackUrl')
    if not isinstance(origin, str):
        raise ValueError('install observation lacks stackUrl to verify served Console assets')
    bundle = load_console_bundle(source.package, package_template,
                                 source.fetch_package or installer_package.anonymous_https_get)
    if source.https_request is not None:
        return verify_console_bundle(source.https_request, origin, (bundle, expected))
    transport = default_https_transport()
    try:
        return verify_console_bundle(transport, origin, (bundle, expected))
    finally:
        close = getattr(transport, 'close', None)
        if callable(close):
            close()


def observed_identities(install: dict, deployed_template: dict, source: InstalledFrom) -> dict:
    package_template = (source.package / installer_package.ENTRY_TEMPLATE).read_bytes()
    package_manifest = (source.package / installer_package.PACKAGE_MANIFEST).read_bytes()
    server_digest = install['imageDigest']
    if source.qualification_package is None:
        template_sha = packaged_template_sha256(deployed_template, package_template)
        installer_package.require_server_image(package_template, server_digest, 'installer.package')
        identities = {'serverDigest': server_digest, 'installerSha': source.installer_sha,
                      'templateSha256': template_sha}
    else:
        qual_template = (source.qualification_package / installer_package.ENTRY_TEMPLATE).read_bytes()
        qual_manifest = (source.qualification_package / installer_package.PACKAGE_MANIFEST).read_bytes()
        qual_sha = packaged_template_sha256(deployed_template, qual_template)
        customer_sha = installer_package.sha256_digest(package_template)
        if qual_sha == customer_sha:
            raise ValueError('qualification template must differ from the customer installer package template')
        installer_package.require_same_files(package_manifest, qual_manifest)
        installer_package.require_server_image(package_template, server_digest, 'installer.package')
        installer_package.require_server_image(qual_template, server_digest, 'installer.qualificationPackage')
        identities = {'serverDigest': server_digest, 'installerSha': source.installer_sha,
                      'templateSha256': customer_sha, 'qualificationTemplateSha256': qual_sha}
    identities['consoleBundleSha256'] = _observed_console_sha256(install, source, (package_template, package_manifest))
    return identities


def runs_itself_observed(proof: dict | None) -> dict:
    """Runs-Itself installs its own stacks, so only its own proof says what they ran."""
    proof = proof or {}
    recorded = {'serverDigest': proof.get('imageDigest'), 'installerSha': proof.get('harnessSha'),
                'templateSha256': proof.get('templateSha256'),
                'qualificationTemplateSha256': proof.get('qualificationTemplateSha256')}
    return {name: value for name, value in recorded.items() if isinstance(value, str)}


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _install_facts_ok(install: dict) -> dict[str, bool]:
    size = install.get('imageSizeBytes')
    digest_ok = all(bool(promise.DIGEST_RE.fullmatch(str(install.get(key) or '')))
                    for key in ('imageDigest', 'resolvedPlatformImageDigest'))
    url = install.get('stackUrl')
    return {
        'create-complete': (install.get('orchestrator') == 'ecs'
                            and install.get('cpuArchitecture') in ('ARM64', 'X86_64')
                            and _positive_int(install.get('healthyTaskCount'))
                            and install.get('defaultImage') == 'postgis-only'
                            and install.get('publishedAotImage') is True),
        'redis-off': install.get('redis') is False,
        'hardened-profile': install.get('protectionProfile') == 'Hardened',
        'running-image-digest': digest_ok,
        'image-size-budget': _positive_int(size) and size <= RC_IMAGE_SIZE_BUDGET,
        'https-ready': isinstance(url, str) and url.startswith('https://'),
    }


def install_checks(install: dict | None, healthy: Callable[[], bool]) -> tuple[int, int]:
    """Check the seven install facts plus settled readiness; missing facts fail every check."""
    total = len(INSTALL_CHECKS)
    if not isinstance(install, dict):
        return total, total
    checks = _install_facts_ok(install)
    checks['healthy-ten-minutes-after-ready'] = checks['https-ready'] and bool(healthy())
    return total, sum(not passed for passed in checks.values())


def settled_health(install: dict, probe: Callable[[str], int], sleep: Callable[[float], None] = time.sleep) -> bool:
    ready_at = instant(install.get('observedAt'))
    url = install.get('stackUrl')
    if ready_at is None or not isinstance(url, str) or not url.startswith('https://'):
        return False
    remaining = HEALTH_SETTLE_SECONDS - (dt.datetime.now(dt.timezone.utc) - ready_at).total_seconds()
    if remaining > 0:
        sleep(remaining)
    return probe(url.rstrip('/') + '/healthz/ready') == HTTPStatus.OK


def journey_checks(result: dict | None) -> tuple[int, int]:
    if not isinstance(result, dict) or result.get('executed') is not True:
        return 1, 1
    expected = result.get('expectedCheckCount')
    raw_checks = result.get('checks')
    if not _positive_int(expected) or not isinstance(raw_checks, list):
        return 1, 1
    expected = max(expected, len(JOURNEY_STEPS))
    if any(not isinstance(item, str) or not item.strip() for item in raw_checks):
        return expected, expected
    row_ok = 'row' not in result or result.get('row') == 'journey-installed'
    count_ok = 'checkCount' not in result or result.get('checkCount') == len(raw_checks)
    passed = len(set(raw_checks))
    ok = row_ok and count_ok and result.get('passed') is True and passed == expected
    return expected, 0 if ok else max(1, expected - min(passed, expected))


def _waf_reader_ok(entry: dict, oracle: int) -> bool:
    return (entry.get('status') == 'pass' and type(entry.get('forbidden403')) is int
            and entry['forbidden403'] == 0 and type(entry.get('featureCount')) is int
            and entry['featureCount'] == oracle and type(entry.get('expectedCount')) is int
            and entry['expectedCount'] == oracle)


def clients_through_waf_checks(result: dict | None) -> tuple[int, int]:
    if not isinstance(result, dict) or result.get('schema') != WAF_SCHEMA:
        return 1, 1
    oracle, readers, cleanup = result.get('oracle'), result.get('readers'), result.get('cleanup')
    if not _positive_int(oracle) or not isinstance(readers, list) or not isinstance(cleanup, dict):
        return 1, 1
    total = len(WAF_READERS) + 1
    by_id = {entry.get('id'): entry for entry in readers if isinstance(entry, dict)}
    if len(by_id) != len(readers) or set(by_id) != set(WAF_READERS):
        return total, total
    failed = sum(not _waf_reader_ok(by_id[name], oracle) for name in WAF_READERS)
    failed += int(not (cleanup.get('id') == 'cleanup' and cleanup.get('status') == 'pass'))
    declared = counted_checks(result)
    return total, failed if declared == (total, failed) else max(1, failed)


def counted_checks(result: dict | None) -> tuple[int, int]:
    checks = (result or {}).get('checks') or {}
    total, failed = checks.get('total'), checks.get('failed')
    if type(total) is not int or type(failed) is not int or total <= 0 or not 0 <= failed <= total:
        return 1, 1
    return total, failed


def live_regression_checks(result: dict | None) -> tuple[int, int]:
    if not isinstance(result, dict) or result.get('schema') != LIVE_ROUND_SCHEMA:
        return 1, 1
    total, failed = counted_checks(result)
    counts, not_passing = result.get('counts'), result.get('notPassing')
    if (not isinstance(counts, dict) or set(counts) != set(LIVE_ROUND_OUTCOMES)
            or any(type(v) is not int or v < 0 for v in counts.values()) or not isinstance(not_passing, list)):
        return total, total
    consistent = (sum(counts.values()) == total and total - counts['passed'] == failed
                  and len(not_passing) == failed - counts['missing']
                  and all(isinstance(item, dict) for item in not_passing))
    return total, failed if consistent else max(1, failed)


def runs_itself_checks(proof: dict | None) -> tuple[int, int]:
    rows = (proof or {}).get('rows')
    if not isinstance(rows, dict):
        return len(RUNS_ITSELF_ROWS), len(RUNS_ITSELF_ROWS)
    passed = [row for row in RUNS_ITSELF_ROWS if isinstance(rows.get(row), dict) and rows[row].get('status') == 'PASS']
    failed = len(RUNS_ITSELF_ROWS) - len(passed)
    invariants_ok = (proof.get('status') == 'PASS' and proof.get('freshInstall') is True
                     and proof.get('watchdogMode') == 'Act' and proof.get('notificationTapConfirmed') is True)
    return len(RUNS_ITSELF_ROWS), failed if invariants_ok else max(1, failed)


def candidate_binding_failures(row: str, result: dict | None, lock_bytes: bytes) -> int:
    """Count candidate identity mismatches on proofs that carry their own binding fields."""
    if not isinstance(result, dict) or row not in ('install', 'runs-itself', 'journey-installed'):
        return 0
    if row == 'journey-installed':
        return int(result.get('consoleSha') != source_revision(lock_bytes, 'honua-console'))
    candidate = promise.Candidate.from_lock(lock_bytes)
    expected = {'platformLockDigest': candidate.id, 'serverSha': candidate.server_sha,
                'imageDigest': candidate.identities['serverDigest']}
    if row == 'runs-itself':
        expected['harnessSha'] = candidate.identities['installerSha']
    return sum(expected[key] is None or result.get(key) != expected[key] for key in expected)


def build_row_receipt(row: str, lock_bytes: bytes, measured: tuple[dict, dict | None, tuple[int, int]]) -> dict:
    """Build a row receipt enforcing candidate binding and every observed identity."""
    observed, result, (total, failed) = measured
    binding_failed = candidate_binding_failures(row, result, lock_bytes)
    document = verified_receipt(row, lock_bytes, Measured(observed, (total + binding_failed, failed + binding_failed)))
    if row == 'journey-installed':
        document['consoleSha'] = (result or {}).get('consoleSha')
    return document


def _http_status(url: str) -> int:
    import requests
    try:
        return requests.get(url, timeout=30, allow_redirects=False).status_code
    except requests.RequestException:
        return 0


def _row_checks(args: argparse.Namespace) -> tuple[dict | None, tuple[int, int]]:
    result = read_json(args.result) if args.result else None
    if args.row == 'install':
        return result, install_checks(result, lambda: settled_health(result, _http_status))
    if args.row == 'journey-installed':
        return result, journey_checks(result)
    if args.row == 'clients-through-waf':
        return result, clients_through_waf_checks(result)
    if args.row == 'runs-itself':
        return result, runs_itself_checks(result)
    return result, live_regression_checks(result)


def _row_observed(args: argparse.Namespace) -> dict:
    if args.row == 'runs-itself':
        return runs_itself_observed(read_json(args.result) if args.result else None)
    return (read_json(args.observed) if args.observed else None) or {}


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
            write_json(args.out, identities)
        else:
            result, checks = _row_checks(args)
            document = build_row_receipt(args.row, args.lock.read_bytes(), (_row_observed(args), result, checks))
            write_receipt(args.out, document)
            if document.get('status') != 'pass':
                print(f"::error::round row {args.row} did not pass (status={document.get('status')})", file=sys.stderr)
                return 1
    except (OSError, ValueError, KeyError) as error:
        print(f'::error::round receipts {args.command}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
