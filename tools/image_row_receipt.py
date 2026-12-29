#!/usr/bin/env python3
"""Release promise v2 receipts for the candidate-image rows this repository's gates measure.

Each gate hands over its own result files. The candidate lock is regenerated from the manifest the gate
read and refused unless its sha256 is the candidate ID. `serverDigest` is reported only when every image
digest the gate tested is the pinned index itself or, by the registry's own index, its child for that
architecture. A missing or unreadable result fails its checks; it is never a pass.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Callable, NamedTuple

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import yaml  # noqa: E402

import image_platforms  # noqa: E402
import rc2_rigor as rigor  # noqa: E402
import release_promise_v2 as promise  # noqa: E402
import verify_client_artifacts as client_artifacts  # noqa: E402
from promise_receipt import Measured, observed_names, receipt, write_receipt  # noqa: E402
from round_receipts import counted_checks, read_json, regenerate_lock  # noqa: E402

INDEX = 'index'
SCANNED_ARCHITECTURES = ('amd64', 'arm64')
REQUIRED_SCAN_SEVERITY = 'CRITICAL'
SDK_PACKAGES = ('Honua.Sdk', 'honua-sdk', '@honua/sdk-js')
SDK_OPERATIONS = ('import', 'publish', 'query')
# Suite cells whose every step runs the SDK's own client classes.
SDK_DRIVERS = frozenset({'npm-sdk', 'pypi-sdk', 'nuget-sdk'})
INTEROP_DRIVER = 'interop'
COMMAND_LINE_CLIENT = 'honua'


def published_packages(manifest: dict) -> dict[str, str]:
    """Each client package whose registry bytes match its manifest pin, and the version those bytes carry."""
    verified = client_artifacts.verify_manifest(manifest, github_token=os.environ.get('GH_TOKEN'),
                                                include_identities=True)
    return {manifest['clientArtifacts'][name]['package']: identity['version'] for name, identity in verified.items()}


@dataclass(frozen=True)
class Registries:
    platforms: Callable[[str, str], dict] = image_platforms.registry_image_platform_digests
    revisions: Callable[[str, str], dict] = image_platforms.registry_image_revisions
    packages: Callable[[dict], dict] = published_packages
    document_sha256: Callable[[str], str] = client_artifacts.published_document_sha256


class Evidence(NamedTuple):
    """What one gate run hands over for one candidate."""
    lock_bytes: bytes
    manifest: dict
    results: dict[str, dict | None]
    tested: dict[str, str]
    registries: Registries = Registries()

    @property
    def candidate(self) -> promise.Candidate:
        return promise.Candidate.from_lock(self.lock_bytes)

    @property
    def components(self) -> dict:
        return json.loads(self.lock_bytes)['components']

    @property
    def server_image(self) -> dict:
        return next(item for item in self.components['honua-server']['artifacts'] if item['kind'] == 'image')

    def result(self, name: str) -> dict:
        return self.results.get(name) or {}


@dataclass(frozen=True)
class Outcome:
    """The image digests a gate tested, its named checks and any checks it only counted."""
    tested: dict[str, object]
    checks: dict[str, bool]
    counted: tuple[int, int] = (0, 0)
    sdk_versions: dict[str, str] = field(default_factory=dict)


def _names_image(document: dict, candidate: promise.Candidate) -> bool:
    return (document.get('serverSha') == candidate.server_sha
            and document.get('imageDigest', document.get('serverDigest')) == candidate.identities['serverDigest'])


def _names_candidate(document: dict, candidate: promise.Candidate) -> bool:
    return _names_image(document, candidate) and document.get('platformLockDigest') == candidate.id


def measure_aot_regression(evidence: Evidence) -> Outcome:
    proof = evidence.result('proof')
    return Outcome(rigor.aot_platform_digests(proof),
                   {'candidate': _names_candidate(proof, evidence.candidate), **rigor.aot_checks(proof)})


def measure_aot_soak(evidence: Evidence) -> Outcome:
    proof = evidence.result('proof')
    tested = {proof['architecture']: proof.get('platformDigest')} if isinstance(proof.get('architecture'), str) else {}
    return Outcome(tested, {'candidate': _names_candidate(proof, evidence.candidate), **rigor.soak_checks(proof)})


def measure_security_regression(evidence: Evidence) -> Outcome:
    report, fuzz = evidence.result('report'), evidence.result('fuzz')
    cases = (fuzz.get('summary') or {}).get('casesExecuted')
    return Outcome(evidence.tested, {
        'report': report.get('status') == 'PASS' and _names_candidate(report.get('candidate') or {}, evidence.candidate),
        'parserFuzz': (fuzz.get('status') == 'PASS' and type(cases) is int and cases > 0
                       and _names_image(fuzz.get('candidate') or {}, evidence.candidate)),
        'zeroRestarts': evidence.result('container') == {'restartCount': 0},
    }, counted_checks({'checks': report.get('summary')}))


def measure_agent_default_deny(evidence: Evidence) -> Outcome:
    verdict, report = evidence.result('verdict'), evidence.result('report')
    walked = len(report.get('operations') or []) + len(report.get('routes') or [])
    findings = sum(len(items) for items in (report.get('findings') or {}).values())
    assertions = verdict.get('assertions') or {}
    return Outcome(evidence.tested, {
        'verdict': verdict.get('status') == 'PASS' and _names_candidate(verdict, evidence.candidate),
        'walked': bool(report.get('operations')) and bool(report.get('routes')),
        'assertions': (set(promise.AGENT_DENIAL_ASSERTIONS) <= set(assertions)
                       and all(value is True for value in assertions.values())),
    }, (walked, min(walked, findings)))


def _gate_report(report: dict, expected: frozenset[str]) -> tuple[dict[str, bool], tuple[int, int]]:
    gates = report.get('gates') or []
    failed = sum(not entry.get('status') == entry.get('decided') == 'pass' for entry in gates)
    return ({'everyGateReported': sorted(str(entry.get('gate')) for entry in gates) == sorted(expected),
             'overallStatus': report.get('overallStatus') == 'pass'}, (len(gates), failed))


def _scanned_images(report: dict, gate_prefix: str) -> dict[str, object]:
    scanned = {entry.get('gate'): entry.get('imageDigest') for entry in report.get('gates') or []}
    return {architecture: scanned.get(gate_prefix + architecture) for architecture in SCANNED_ARCHITECTURES}


def measure_sbom(evidence: Evidence) -> Outcome:
    report, prefix = evidence.result('gate-report'), 'sbom-server-image-'
    checks, counted = _gate_report(report, frozenset({'sbom-platform', *(prefix + a for a in SCANNED_ARCHITECTURES)}))
    return Outcome(_scanned_images(report, prefix), checks, counted)


def measure_security_scan(evidence: Evidence) -> Outcome:
    report, prefix = evidence.result('gate-report'), 'security-image-honua-server-'
    checks, counted = _gate_report(report, frozenset({'security-repo', 'security-findings',
                                                      *(prefix + a for a in SCANNED_ARCHITECTURES)}))
    checks['scanSeverity'] = REQUIRED_SCAN_SEVERITY in str(report.get('severity')).split(',')
    return Outcome(_scanned_images(report, prefix), checks, counted)


def observed_schema_versions(evidence: Evidence) -> dict[str, str]:
    """The pinned schema documents whose published bytes match the lock."""
    artifacts = [item for name in promise.SDK_COMPONENTS for item in evidence.components.get(name, {}).get('artifacts', [])
                 if item['kind'] == 'spec']
    return {item['coordinate']: item['version'] for item in artifacts
            if evidence.registries.document_sha256(item['coordinate']) == item['sha256']}


def measure_contract(evidence: Evidence) -> Outcome:
    """The gate reads the server source, so the image is tied to it by the revision label the registry holds."""
    image, candidate = evidence.server_image, evidence.candidate
    revisions = evidence.registries.revisions(image['coordinate'], image['digest'])
    from_source = set(revisions) == set(SCANNED_ARCHITECTURES) and set(revisions.values()) == {candidate.server_sha}
    checks, counted = _gate_report(evidence.result('gate-report'), frozenset({
        'contract-proto', 'contract-rest-sdk', 'contract-suppression'}))
    return Outcome({INDEX: image['digest']} if from_source else {}, {**checks, 'imageRevision': from_source}, counted,
                   {**evidence.registries.packages(evidence.manifest), **observed_schema_versions(evidence)})


def _ran_sdk_classes(cell: dict, step: dict) -> bool:
    """False for the command-line client, which ships in the SDK package and so carries the SDK's name."""
    if cell.get('target') != INTEROP_DRIVER:
        return cell.get('target') in SDK_DRIVERS
    called = str(step.get('api') or '').split()
    return bool(called) and called[0] != COMMAND_LINE_CLIENT


def _operation_passed(suite: dict, client: str, operation: str) -> bool:
    """True when the SDK's own classes ran the operation against the candidate and every attempt passed.

    An interop step names its client; every other step ran the client its cell installed.
    """
    attempts = [step.get('status') for cell in suite.get('results') or [] for step in cell.get('steps') or []
                if step.get('step') == operation and _ran_sdk_classes(cell, step)
                and step.get('client', f"{cell.get('package')} {cell.get('version')}") == client]
    return bool(attempts) and set(attempts) == {'pass'}


def _suite_names_candidate(suite: dict, candidate: promise.Candidate) -> bool:
    server = suite.get('server') or {}
    return (server.get('sourceSha') == candidate.server_sha
            and str(server.get('image')).endswith(f"@{candidate.identities['serverDigest']}"))


def measure_contract_live(evidence: Evidence) -> Outcome:
    suite, candidate = evidence.result('clients'), evidence.candidate
    pinned = candidate.identities['sdkVersions'] or {}
    installed = {cell.get('package'): cell.get('version') for cell in suite.get('results') or []
                 if cell.get('status') == 'pass'}
    return Outcome(evidence.tested, {
        'contractVersions': evidence.result('live').get('status') == 'pass',
        'installedClients': suite.get('status') == 'pass' and _suite_names_candidate(suite, candidate),
        **{f'{package}.{operation}': _operation_passed(suite, f'{package} {pinned.get(package)}', operation)
           for package in SDK_PACKAGES for operation in SDK_OPERATIONS},
    }, sdk_versions={**installed, **observed_schema_versions(evidence)})


class Producer(NamedTuple):
    row: str
    measure: Callable[[Evidence], Outcome]


PRODUCERS = {
    'gate-rc2-aot-regression': Producer('aot-regression', measure_aot_regression),
    'gate-rc2-aot-soak': Producer('aot-soak', measure_aot_soak),
    'gate-security-regression': Producer('security-regression', measure_security_regression),
    'gate-agent-safety': Producer('agent-default-deny', measure_agent_default_deny),
    'gate-sbom': Producer('supply', measure_sbom),
    'gate-security': Producer('supply', measure_security_scan),
    'gate-contract': Producer('sdk-contract', measure_contract),
    'gate-contract-live': Producer('sdk-contract', measure_contract_live),
}


def observed_server_digest(evidence: Evidence, tested: dict[str, object]) -> str | None:
    """The pinned index digest, when each tested digest is that index or its child for the architecture."""
    if not tested:
        return None
    image = evidence.server_image
    published = {INDEX: image['digest']}
    if set(tested) != {INDEX}:
        published.update(evidence.registries.platforms(image['coordinate'], image['digest']))
    matches = all(digest and published.get(architecture) == digest for architecture, digest in tested.items())
    return image['digest'] if matches else None


def build_receipt(gate: str, evidence: Evidence) -> dict:
    """The row's receipt. An identity that is missing or differs from the lock is a failed check too."""
    row, measure = PRODUCERS[gate]
    outcome, identities = measure(evidence), evidence.candidate.identities
    observed = {'serverDigest': observed_server_digest(evidence, outcome.tested), 'sdkVersions': outcome.sdk_versions}
    observed = {name: value for name, value in observed.items() if value}
    checks = {**outcome.checks, **{name: name in observed and observed[name] == identities[name]
                                   for name in observed_names(row)}}
    failing = sorted(name for name, passed in checks.items() if not passed)
    if failing:
        print(f"::warning::{gate}: the {row} receipt records failed checks: {', '.join(failing)}")
    total, failed = outcome.counted
    return receipt(row, evidence.lock_bytes, Measured(observed, (total + len(checks), failed + len(failing))))


def _pairs(values: list[str]) -> dict[str, str]:
    pairs = dict(value.split('=', 1) for value in values)
    if len(pairs) != len(values) or not all(pairs.values()):
        raise ValueError('each name=value argument needs a distinct name and a value')
    return pairs


def _candidate_lock(manifest: Path, frozen: Path | None, candidate_id: str) -> bytes:
    """The frozen lock the gate already verified, else the one its manifest regenerates."""
    if frozen is not None and frozen.is_file():
        if promise.candidate_id(frozen.read_bytes()) != candidate_id:
            raise ValueError(f'{frozen} is not the lock of candidate {candidate_id}')
        return frozen.read_bytes()
    with tempfile.TemporaryDirectory() as scratch:
        lock = Path(scratch) / 'platform-lock.json'
        regenerate_lock(manifest.resolve(), candidate_id, lock)
        return lock.read_bytes()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--gate', choices=PRODUCERS, required=True)
    parser.add_argument('--candidate-id', required=True)
    parser.add_argument('--manifest', type=Path, default=Path('platform-manifest.yaml'))
    parser.add_argument('--lock', type=Path, help='frozen platform-lock.json; regenerated from the manifest when absent')
    parser.add_argument('--result', action='append', default=[], metavar='NAME=PATH', help="one of the gate's result files")
    parser.add_argument('--tested', action='append', default=[], metavar='ARCHITECTURE=DIGEST',
                        help=f"an image digest the gate ran; '{INDEX}' names the multi-architecture index")
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        results = {name: read_json(Path(path)) for name, path in _pairs(args.result).items()}
        evidence = Evidence(_candidate_lock(args.manifest, args.lock, args.candidate_id),
                            yaml.safe_load(args.manifest.read_text(encoding='utf-8')), results, _pairs(args.tested))
        write_receipt(args.out, build_receipt(args.gate, evidence))
    except (OSError, ValueError, KeyError) as error:
        print(f'::error::{args.gate} release promise receipt: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
