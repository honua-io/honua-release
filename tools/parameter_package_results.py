"""Result schemas, CLI parser, and fail-closed merge logic for parameter-packages."""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import datetime as dt
import json
from pathlib import Path

from candidate_lock_file import sha256
from parameter_package_coverage import ParameterPackage

PRODUCER = 'parameter-packages'
CASE_ID = 'every-template-condition'
CASE_RESULTS_SCHEMA = 'honua.gate-case-results/v1'
PREFLIGHT_SCHEMA = 'honua.parameter-packages-preflight/v1'
PACKAGE_RESULT_SCHEMA = 'honua.parameter-package-result/v1'
PASSED, FAILED = 'passed', 'failed'


@dataclass(frozen=True)
class MergeInput:
    preflight_job: str
    install_job: str
    preflight_doc: dict | None
    package_docs: Mapping[str, dict | None]
    catalog: Sequence[ParameterPackage]


def preflight_result(lock_sha: str, status: str, detail: str, covered: tuple[int, list[str]] = (0, [])) -> dict:
    count, names = covered
    return {
        'schema': PREFLIGHT_SCHEMA, 'candidateLockSha256': lock_sha, 'status': status,
        'detail': detail, 'requiredConditionCount': count, 'packages': names,
    }


def package_result(lock_sha: str, package: str, outcome: tuple[str, str], evidence: str) -> dict:
    status, detail = outcome
    return {
        'schema': PACKAGE_RESULT_SCHEMA, 'candidateLockSha256': lock_sha, 'package': package,
        'status': status, 'detail': detail, 'evidence': evidence,
        'observedAt': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }


def case_result(lock_bytes: bytes, run_url: str, outcome: tuple[str, str]) -> dict:
    status, detail = outcome
    return {
        'schema': CASE_RESULTS_SCHEMA, 'producer': PRODUCER, 'candidateLockSha256': sha256(lock_bytes),
        'cases': [{'id': CASE_ID, 'status': status, 'detail': detail, 'evidence': run_url}],
    }


def _preflight_problems(preflight_job: str, preflight_doc: dict | None, expected: tuple[str, list[str]]) -> list[str]:
    lock_sha, expected_names = expected
    if preflight_job != 'success':
        detail = preflight_doc.get('detail') if isinstance(preflight_doc, dict) else ''
        return [f'preflight finished {preflight_job}' + (f': {detail}' if detail else '')]
    if not isinstance(preflight_doc, dict) or preflight_doc.get('schema') != PREFLIGHT_SCHEMA:
        return ['missing or unreadable preflight result']
    if preflight_doc.get('candidateLockSha256') != lock_sha:
        return ['preflight result names another candidate lock']
    if preflight_doc.get('status') != PASSED:
        return [str(preflight_doc.get('detail') or 'preflight failed')]
    if preflight_doc.get('packages') != expected_names:
        return ['preflight package list differs from canonical catalog']
    count = preflight_doc.get('requiredConditionCount')
    if type(count) is not int or count <= 0:
        return ['preflight reported no covered conditions']
    return []


def _package_problems(name: str, doc: dict | None, lock_sha: str) -> str | None:
    if not isinstance(doc, dict) or doc.get('schema') != PACKAGE_RESULT_SCHEMA:
        return f'{name}: missing or unreadable package result'
    if doc.get('candidateLockSha256') != lock_sha:
        return f'{name}: result names another candidate lock'
    if doc.get('package') != name:
        return f'{name}: result names another package ({doc.get("package")})'
    if doc.get('status') != PASSED:
        return f'{name}: {doc.get("detail") or doc.get("status") or "failed"}'
    return None


def _first_observed(merge_input: MergeInput) -> str | None:
    """When the first package was tested, or None when a package does not say."""
    moments = [merge_input.package_docs[package.name].get('observedAt') for package in merge_input.catalog]
    return min(moments) if all(moments) else None


def merge_package_results(lock_bytes: bytes, run_url: str, merge_input: MergeInput) -> dict:
    lock_sha = sha256(lock_bytes)
    expected_names = [pkg.name for pkg in merge_input.catalog]
    problems = _preflight_problems(merge_input.preflight_job, merge_input.preflight_doc, (lock_sha, expected_names))
    if problems:
        return case_result(lock_bytes, run_url, (FAILED, '; '.join(problems)))
    for name in expected_names:
        if issue := _package_problems(name, merge_input.package_docs.get(name), lock_sha):
            problems.append(issue)
    if unexpected := sorted(set(merge_input.package_docs) - set(expected_names)):
        problems.append(f'unexpected package results: {", ".join(unexpected)}')
    if merge_input.install_job != 'success' and not problems:
        problems.append(f'install matrix finished {merge_input.install_job}')
    if problems:
        return case_result(lock_bytes, run_url, (FAILED, '; '.join(problems)))
    count = merge_input.preflight_doc['requiredConditionCount']
    detail = (f'{len(expected_names)} parameter packages installed, verified, and deleted covering '
              f'{count} parameter-driven conditions (including default Cognito sign-in); '
              f'preflight: {merge_input.preflight_doc["detail"]}')
    results = case_result(lock_bytes, run_url, (PASSED, detail))
    results['cases'][0]['observedAt'] = _first_observed(merge_input)
    return results


def read_optional_json(path: Path) -> dict | None:
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def load_package_results(results_dir: Path) -> dict[str, dict | None]:
    docs: dict[str, dict | None] = {}
    if not results_dir.is_dir():
        return docs
    for path in sorted(results_dir.rglob('package-result.json')):
        doc = read_optional_json(path)
        fallback = path.parent.name.removeprefix('parameter-package-')
        name = doc.get('package') if isinstance(doc, dict) and isinstance(doc.get('package'), str) else fallback
        docs[name] = doc
    return docs


def write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')


def build_parser(description: str | None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    preflight = sub.add_parser('preflight')
    preflight.add_argument('--lock', type=Path, required=True)
    preflight.add_argument('--out', type=Path, required=True)
    run_pkg = sub.add_parser('run-package')
    run_pkg.add_argument('--package', required=True)
    run_pkg.add_argument('--lock', type=Path, required=True)
    run_pkg.add_argument('--journal-dir', type=Path, required=True)
    run_pkg.add_argument('--run-url', required=True)
    run_pkg.add_argument('--out', type=Path, required=True)
    cleanup = sub.add_parser('cleanup')
    cleanup.add_argument('--journal-dir', type=Path, required=True)
    merge = sub.add_parser('merge')
    merge.add_argument('--lock', type=Path, required=True)
    merge.add_argument('--preflight', type=Path, required=True)
    merge.add_argument('--results-dir', type=Path, required=True)
    merge.add_argument('--preflight-job', required=True)
    merge.add_argument('--install-job', required=True)
    merge.add_argument('--run-url', required=True)
    merge.add_argument('--out', type=Path, required=True)
    return parser
