#!/usr/bin/env python3
"""Run-result normalizer for the six other-conformance release gate suites.

Normalizes the disparate candidate-bound outputs of the EDR, CoverageJSON, GeoTIFF,
cloud-native format (CNG), OGC API building-block, and OGC API Maps conformance suites
into one fail-closed honua.gate-case-results/v1 artifact naming candidateLockSha256 for
the `other-conformance` release gate case.
"""
from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sys
from typing import Callable

import yaml

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from candidate_lock_file import MANIFEST, ReleaseRepository, sha256
from launch_stack_observations import one
from parameter_package_results import CASE_RESULTS_SCHEMA, FAILED, PASSED, read_optional_json, write_json

PRODUCER, CASE_ID = 'other-conformance-suites', 'other-conformance'
SUITE_PROVENANCE_SCHEMA = 'honua.other-conformance-provenance/v1'
SUITE_IDS = ('edr', 'coveragejson', 'geotiff', 'cng', 'ogc-api-building-block', 'ogc-api-maps')
ARTIFACT_PREFIX = 'other-conformance-'
BUILDING_BLOCK_VALIDATORS, MAPS_VALIDATORS = ('cql2', 'mvt', 'maps', 'schemathesis'), ('maps',)
COMMIT_RE, DIGEST_RE = re.compile(r'^[0-9a-f]{40}$'), re.compile(r'^sha256:[0-9a-f]{64}$')
EDR_SCHEMA = 'honua.cite-diagnostic/v1'
COVJSON_SCHEMA, COVJSON_RECEIPT_SCHEMA = 'honua.coveragejson-evidence/v1', 'honua.certification-evidence-receipt/v2'
GEOTIFF_SCHEMA, CNG_SCHEMA = 'honua.geotiff11-cite-evidence/v1', 'honua.protocol-certification-fragment/v1'


@dataclass(frozen=True)
class CandidatePin:
    lock_sha256: str
    source_sha: str
    image_digest: str
    image_ref: str

@dataclass(frozen=True)
class ObservedImage:
    image_ref: str
    digest: str
    revision: str

@dataclass(frozen=True)
class NormalizeInputs:
    results_dir: Path
    jobs: Mapping[str, str] | None = None

@dataclass(frozen=True)
class OgcSuiteSpec:
    suite_id: str
    required_validators: tuple[str, ...]

def _is_int(value: object) -> bool:
    return type(value) is int


def _canonical_compact_bytes(document: object) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False).encode('utf-8')


def extract_candidate_pin(lock_bytes: bytes) -> CandidatePin:
    lock = json.loads(lock_bytes)
    server = lock['components']['honua-server']
    source_sha = str(server['sourceRevision'])
    if not COMMIT_RE.fullmatch(source_sha):
        raise ValueError(f'Invalid honua-server sourceRevision: {source_sha!r}')
    image_artifact = one([item for item in server['artifacts'] if item.get('kind') == 'image'],
                         'Candidate lock must declare one honua-server image artifact')
    digest = str(image_artifact['digest'])
    if not DIGEST_RE.fullmatch(digest):
        raise ValueError(f'Invalid honua-server image digest: {digest!r}')
    coordinate = str(image_artifact['coordinate']).split('@', 1)[0]
    colon = coordinate.rfind(':')
    repo = coordinate[:colon] if colon > coordinate.rfind('/') else coordinate
    if not repo:
        raise ValueError('Candidate lock honua-server image coordinate is empty')
    return CandidatePin(sha256(lock_bytes), source_sha, digest, f'{repo}@{digest}')


def extract_candidate_cut_at(lock_bytes: bytes, repository: ReleaseRepository | None = None) -> str:
    source = json.loads(lock_bytes).get('source')
    if not isinstance(source, dict):
        raise ValueError('Candidate lock is missing source metadata')
    commit, expected = str(source.get('commit') or ''), str(source.get('manifestSha256') or '')
    if not COMMIT_RE.fullmatch(commit) or not DIGEST_RE.fullmatch(expected):
        raise ValueError('Candidate lock source.commit or source.manifestSha256 is invalid')
    manifest_bytes = (repository or ReleaseRepository()).file(commit, MANIFEST)
    if sha256(manifest_bytes) != expected:
        raise ValueError('platform-manifest.yaml at source.commit does not match source.manifestSha256')
    manifest = yaml.safe_load(manifest_bytes)
    cut_at = (manifest.get('protocolCertification') or {}).get('candidateCutAt') if isinstance(manifest, dict) else None
    if not isinstance(cut_at, str) or not cut_at.strip() or datetime.fromisoformat(cut_at.replace('Z', '+00:00')).tzinfo is None:
        raise ValueError(f'Invalid or missing protocolCertification.candidateCutAt: {cut_at!r}')
    return cut_at


def write_suite_provenance(pin: CandidatePin, suite: str, observed: ObservedImage) -> dict:
    if suite not in SUITE_IDS:
        raise ValueError(f'Unknown conformance suite: {suite}')
    if observed.digest != pin.image_digest or observed.revision != pin.source_sha:
        raise ValueError(f'{suite}: observed {observed.digest}@{observed.revision} differs from locked {pin.image_digest}@{pin.source_sha}')
    if not observed.image_ref.endswith(f'@{pin.image_digest}'):
        raise ValueError(f'{suite}: image ref {observed.image_ref!r} does not pin {pin.image_digest}')
    return {
        'schema': SUITE_PROVENANCE_SCHEMA, 'suite': suite, 'candidateLockSha256': pin.lock_sha256,
        'serverImage': observed.image_ref, 'imageDigest': observed.digest, 'sourceSha': observed.revision,
    }


def _edr_problem(suite_dir: Path, pin: CandidatePin) -> str | None:
    doc = read_optional_json(suite_dir / 'cite-edr-diagnostic.json')
    if doc is None or doc.get('schema') != EDR_SCHEMA:
        return 'missing or unreadable cite-edr-diagnostic.json'
    candidate = doc.get('candidate')
    if not isinstance(candidate, dict) or candidate.get('imageDigest') != pin.image_digest \
            or candidate.get('sourceSha') != pin.source_sha:
        return 'candidate digest or source SHA mismatch'
    if doc.get('infrastructureErrors'):
        return f'infrastructure errors: {doc["infrastructureErrors"][0]}'
    if doc.get('status') != 'diagnostic-green':
        return f'status is {doc.get("status")!r}'
    totals = doc.get('totals')
    keys = ('total', 'passed', 'failed', 'skipped', 'canttell')
    if not isinstance(totals, dict) or not all(_is_int(totals.get(k)) for k in keys):
        return 'missing or non-integer totals'
    if totals['total'] <= 0 or totals['passed'] != totals['total'] or any(totals[k] for k in keys[2:]):
        return f'non-passing totals: {totals}'
    return None


def _covjson_raw_problem(suite_dir: Path, doc: dict, payload: dict) -> str | None:
    raw_path = suite_dir / 'coveragejson-raw-results.json'
    try:
        raw_bytes = raw_path.read_bytes()
        raw = json.loads(raw_bytes)
    except (OSError, ValueError):
        return 'missing or unreadable coveragejson-raw-results.json'
    if not isinstance(raw, dict):
        return 'coveragejson-raw-results.json is not a JSON object'
    raw_digest = sha256(raw_bytes)
    if doc.get('raw_results_sha256') != raw_digest or payload.get('raw_results_sha256') != raw_digest:
        return 'raw_results_sha256 mismatch'
    if raw.get('result') != 'pass' or not _is_int(raw.get('total_tests')) or raw['total_tests'] <= 0 \
            or not _is_int(raw.get('failed_tests')) or raw['failed_tests'] != 0:
        return f'raw results did not pass: result={raw.get("result")!r}'
    return None


def _coveragejson_problem(suite_dir: Path, pin: CandidatePin) -> str | None:
    doc = read_optional_json(suite_dir / 'coveragejson-evidence.json')
    if doc is None or doc.get('schema') != COVJSON_SCHEMA:
        return 'missing or unreadable coveragejson-evidence.json'
    receipt = doc.get('receipt')
    if not isinstance(receipt, dict) or receipt.get('schema') != COVJSON_RECEIPT_SCHEMA:
        return 'missing or invalid CoverageJSON receipt'
    if doc.get('evidence_digest') != sha256(_canonical_compact_bytes(receipt)):
        return 'evidence_digest mismatch'
    identity = receipt.get('identity')
    if not isinstance(identity, dict) or identity.get('image_digest') != pin.image_digest \
            or identity.get('source_sha') != pin.source_sha:
        return 'candidate digest or source SHA mismatch'
    if receipt.get('result') != 'pass':
        return f'receipt result is {receipt.get("result")!r}'
    try:
        payload = json.loads(base64.b64decode(receipt['payload_base64'], validate=True))
    except (KeyError, TypeError, ValueError):
        return 'unreadable receipt payload_base64'
    tests = payload.get('tests') if isinstance(payload, dict) else None
    if not isinstance(tests, list) or not tests or any(not isinstance(t, dict) or t.get('result') != 'pass' for t in tests):
        return 'receipt payload has no passing tests or contains a failed test'
    return _covjson_raw_problem(suite_dir, doc, payload)


def _geotiff_op_problem(op: object) -> str | None:
    if not isinstance(op, dict):
        return 'operation entry is not a JSON object'
    if op.get('applicability') != 'applicable':
        return None
    if op.get('verdict') != 'pass':
        return f'operation {op.get("id")} verdict is {op.get("verdict")!r}'
    counts = op.get('counts')
    if not isinstance(counts, dict) or not all(_is_int(counts.get(k)) for k in ('total', 'passed', 'failed', 'skipped', 'canttell')):
        return f'operation {op.get("id")} has invalid counts'
    if counts['total'] <= 0 or counts['failed'] != 0 or counts['skipped'] != 0 or counts['canttell'] != 0:
        return f'operation {op.get("id")} had non-passing counts'
    if op.get('errors'):
        return f'operation {op.get("id")} recorded errors'
    return None


def _geotiff_problem(suite_dir: Path, pin: CandidatePin) -> str | None:
    doc = read_optional_json(suite_dir / 'evidence.json')
    if doc is None or doc.get('schema') != GEOTIFF_SCHEMA:
        return 'missing or unreadable evidence.json'
    candidate = doc.get('candidate')
    if not isinstance(candidate, dict) or candidate.get('sourceSha') != pin.source_sha \
            or str(candidate.get('serverImage', '')) != pin.image_ref:
        return 'candidate image or source SHA mismatch'
    ets = doc.get('ets')
    if not isinstance(ets, dict) or not ets.get('pinnedCommitSha') \
            or ets.get('observedCommitSha') != ets.get('pinnedCommitSha'):
        return 'ETS commit SHA mismatch'
    if doc.get('allApplicablePassed') is not True:
        return 'allApplicablePassed is not true'
    ops = doc.get('operations')
    if not isinstance(ops, list) or not any(isinstance(op, dict) and op.get('applicability') == 'applicable' for op in ops):
        return 'no applicable GeoTIFF operations recorded'
    return next((problem for op in ops if (problem := _geotiff_op_problem(op))), None)


def _cng_problem(suite_dir: Path, pin: CandidatePin) -> str | None:
    doc = read_optional_json(suite_dir / 'protocol-certification-fragment.json')
    if doc is None or doc.get('schema') != CNG_SCHEMA:
        return 'missing or unreadable protocol-certification-fragment.json'
    candidate = doc.get('candidate')
    if not isinstance(candidate, dict) or candidate.get('image_digest') != pin.image_digest \
            or candidate.get('source_sha') != pin.source_sha:
        return 'candidate digest or source SHA mismatch'
    receipt = doc.get('cell_receipt')
    if not isinstance(receipt, dict) or not all(_is_int(receipt.get(k)) for k in ('governed_cells', 'executed', 'passed')):
        return 'missing or invalid cell_receipt'
    if receipt['governed_cells'] <= 0 or receipt['executed'] <= 0 or receipt['passed'] <= 0:
        return 'no CNG cells executed and passed'
    observations = doc.get('observations')
    if not isinstance(observations, list) or not observations:
        return 'no CNG observations recorded'
    hard_gated = [obs for obs in observations if isinstance(obs, dict) and obs.get('hard_gated') is True]
    if not hard_gated:
        return 'no hard-gated CNG observations recorded'
    failed = [obs for obs in observations if not isinstance(obs, dict) or obs.get('result') == 'fail']
    if failed:
        return f'{len(failed)} CNG observation(s) failed'
    unmet = [obs for obs in hard_gated if obs.get('executed') is not True or obs.get('result') != 'pass']
    if unmet:
        return f'{len(unmet)} hard-gated CNG cell(s) did not pass'
    return None


def _parse_validator_tsv(path: Path) -> dict[str, str] | str:
    try:
        lines = [line for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]
    except OSError:
        return 'missing or unreadable validator-status.tsv'
    if not lines:
        return 'empty validator-status.tsv'
    statuses: dict[str, str] = {}
    for line in lines:
        parts = line.split('\t')
        if len(parts) != 2 or not parts[0] or parts[0] in statuses:
            return f'malformed or duplicate validator-status.tsv row: {line!r}'
        statuses[parts[0]] = parts[1].strip()
    return statuses


def _ogc_validator_problem(suite_dir: Path, pin: CandidatePin, spec: OgcSuiteSpec) -> str | None:
    candidate = read_optional_json(suite_dir / 'candidate.json')
    if candidate is None or candidate.get('sourceSha') != pin.source_sha \
            or candidate.get('imageRevision') != pin.source_sha:
        return 'missing or mismatched candidate.json'
    provenance = read_optional_json(suite_dir / 'suite-provenance.json')
    if provenance is None or provenance.get('schema') != SUITE_PROVENANCE_SCHEMA \
            or provenance.get('suite') != spec.suite_id \
            or provenance.get('candidateLockSha256') != pin.lock_sha256 \
            or provenance.get('imageDigest') != pin.image_digest \
            or provenance.get('sourceSha') != pin.source_sha:
        return 'missing or mismatched suite-provenance.json'
    parsed = _parse_validator_tsv(suite_dir / 'validator-status.tsv')
    if isinstance(parsed, str):
        return parsed
    missing = [name for name in spec.required_validators if name not in parsed]
    if missing:
        return f'missing validator results: {", ".join(missing)}'
    failing = [f'{name}={code}' for name, code in parsed.items() if code != '0']
    if failing:
        return f'failing validators: {", ".join(failing)}'
    return None


SUITE_CHECKERS: dict[str, Callable[[Path, CandidatePin], str | None]] = {
    'edr': _edr_problem,
    'coveragejson': _coveragejson_problem,
    'geotiff': _geotiff_problem,
    'cng': _cng_problem,
    'ogc-api-building-block': lambda d, p: _ogc_validator_problem(d, p, OgcSuiteSpec('ogc-api-building-block', BUILDING_BLOCK_VALIDATORS)),
    'ogc-api-maps': lambda d, p: _ogc_validator_problem(d, p, OgcSuiteSpec('ogc-api-maps', MAPS_VALIDATORS)),
}


def _resolve_suite_dir(results_dir: Path, suite_id: str) -> Path | None:
    for candidate in (results_dir / suite_id, results_dir / f'{ARTIFACT_PREFIX}{suite_id}'):
        if candidate.is_dir():
            return candidate
    return None


def _evaluate_suite(suite_id: str, pin: CandidatePin, inputs: NormalizeInputs) -> str | None:
    job_problem = None
    if inputs.jobs is not None and inputs.jobs.get(suite_id) != 'success':
        job_problem = f'job finished {inputs.jobs.get(suite_id) or "missing"}'
    suite_dir = _resolve_suite_dir(inputs.results_dir, suite_id)
    artifact_problem = 'missing suite results directory' if suite_dir is None else SUITE_CHECKERS[suite_id](suite_dir, pin)
    parts = [part for part in (job_problem, artifact_problem) if part]
    return f'{suite_id}: {"; ".join(parts)}' if parts else None


def normalize_suite_results(lock_bytes: bytes, run_url: str, inputs: NormalizeInputs) -> dict:
    pin = extract_candidate_pin(lock_bytes)
    problems: list[str] = []
    if inputs.jobs is not None and 'prepare' in inputs.jobs and inputs.jobs['prepare'] != 'success':
        problems.append(f'prepare: job finished {inputs.jobs["prepare"] or "missing"}')
    for suite_id in SUITE_IDS:
        if problem := _evaluate_suite(suite_id, pin, inputs):
            problems.append(problem)
    status = FAILED if problems else PASSED
    detail = '; '.join(problems) if problems else f'all {len(SUITE_IDS)} conformance suites passed ({", ".join(SUITE_IDS)})'
    return {
        'schema': CASE_RESULTS_SCHEMA, 'producer': PRODUCER, 'candidateLockSha256': pin.lock_sha256,
        'cases': [{'id': CASE_ID, 'status': status, 'detail': detail, 'evidence': run_url}],
    }


def _parse_jobs_map(raw: str) -> dict[str, str]:
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError('--jobs-json must be a JSON object')
    return {str(k): str(v.get('result') or '') if isinstance(v, dict) else str(v or '') for k, v in parsed.items()}


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    for name, flags in (
        ('extract-lock', (('--lock', Path, True), ('--github-output', Path, False), ('--repo-root', Path, False))),
        ('write-provenance', (('--lock', Path, True), ('--suite', SUITE_IDS, True), ('--image-ref', str, True),
                              ('--observed-digest', str, True), ('--observed-revision', str, True), ('--out', Path, True))),
        ('normalize', (('--lock', Path, True), ('--results-dir', Path, True), ('--run-url', str, True),
                       ('--jobs-json', str, False), ('--out', Path, True))),
    ):
        cmd = sub.add_parser(name)
        for flag, kind, required in flags:
            cmd.add_argument(flag, required=required, **({'choices': kind} if isinstance(kind, tuple) else {'type': kind}))
    return parser


def _cmd_extract_lock(args: argparse.Namespace) -> int:
    lock_bytes = args.lock.read_bytes()
    pin = extract_candidate_pin(lock_bytes)
    repo = ReleaseRepository(root=args.repo_root) if args.repo_root is not None else ReleaseRepository()
    payload = {
        'candidate_lock_sha256': pin.lock_sha256, 'server_source_sha': pin.source_sha,
        'server_image_digest': pin.image_digest, 'server_image_ref': pin.image_ref,
        'candidate_cut_at': extract_candidate_cut_at(lock_bytes, repo),
    }
    output_path = args.github_output or (Path(os.environ['GITHUB_OUTPUT']) if os.environ.get('GITHUB_OUTPUT') else None)
    if output_path is not None:
        with output_path.open('a', encoding='utf-8') as stream:
            stream.writelines(f'{key}={value}\n' for key, value in payload.items())
    print(json.dumps(payload, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == 'extract-lock':
            return _cmd_extract_lock(args)
        if args.command == 'write-provenance':
            pin = extract_candidate_pin(args.lock.read_bytes())
            observed = ObservedImage(args.image_ref, args.observed_digest, args.observed_revision)
            write_json(args.out, write_suite_provenance(pin, args.suite, observed))
            return 0
        jobs = _parse_jobs_map(args.jobs_json) if args.jobs_json is not None else None
        result = normalize_suite_results(args.lock.read_bytes(), args.run_url, NormalizeInputs(args.results_dir, jobs))
        write_json(args.out, result)
        case = result['cases'][0]
        print(f'{case["id"]}: {case["status"]} {case["detail"]}'.rstrip())
        return 0 if case['status'] == PASSED else 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f'::error::other-conformance-suites: {type(error).__name__}: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
