#!/usr/bin/env python3
"""GA capability gate: every GA capability of the candidate server must carry its proof.

The corpus is read from the candidate's own capability matrix
(`docs/gis/data/capability-matrix.v1.json` at the candidate SHA). A capability is GA when it has
a surface of its own, at least one implemented entry, and a status that is not preview,
experimental, internal, deferred or roadmap. Each GA capability fails the gate when it lacks:

  proving      `provingTestCount` at or above the ledger floor;
  security     a proving test in the candidate's `feature-catalog.json` whose name shows an
               authentication, authorization, isolation or injection check;
  interop      for a protocol-facing capability (a ledger protocol category, a joined CITE suite
               or a client-interop crosswalk), a client-interop result no older than
               `interopMaxAgeDays` at the time of the check;
  cite         a 100% pass rate on every CITE suite the matrix joins;
  evaluation   for an AI capability, a passing candidate evaluation receipt for every declared
               evaluation reference in certification/ga-capabilities.v1.json.

Every skill the candidate ships (`skills/*/SKILL.md`) also fails the gate without a fresh, passing
with/without evaluation of that exact skill content; see tools/skill_evals.py.

The ledger has no exemption list; a capability leaves the gate only by leaving GA at the candidate.
A missing or malformed input fails closed. `--diagnostic` reports without writing a receipt.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple

import evaluation_receipts
import skill_evals
import nightly_capabilities
import source_facts  # imports rc_gate_window, which puts certification/ on sys.path
from capability_status import capability_is_implemented  # noqa: E402
from execution_order import instant  # noqa: E402  the admission parser: UTC 'Z' stamps only

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / 'certification/ga-capabilities.v1.json'
CONTRACT = ROOT / 'certification/release-promise.v1.json'
MATRIX = 'docs/gis/data/capability-matrix.v1.json'
CATALOG = 'docs/gis/data/feature-catalog.json'
ROW = 'ga-capabilities'
RECEIPT = Path('ga-capabilities.json')
REPORT = Path('ga-capabilities-report.json')
SHOWN_FINDINGS = 200
FULL_PASS_RATE = 100.0
LEDGER_KEYS = frozenset({'schema', 'authority', 'minProvingTests', 'interopMaxAgeDays',
                         'nonGaStatuses', 'protocolCategories', 'aiCategories',
                         'securityTestPattern', 'evaluations', 'skillEvaluations'})


class Unavailable(Exception):
    pass


class Verdict(NamedTuple):
    """Per-capability results and per-shipped-skill rows of one candidate."""
    capabilities: list[dict]
    skills: list[dict]


class CandidateFiles(NamedTuple):
    """Candidate matrix, feature catalog, and evaluation receipt outcomes keyed by reference."""
    matrix: dict
    catalog: dict
    evaluation_outcomes: dict[str, dict] | None = None


class EvaluationEvidence(NamedTuple):
    """Known promise rows, candidate evaluation outcomes, and the evaluation clock."""
    rows: set[str]
    outcomes: dict[str, dict]
    now: dt.datetime


def _positive_int(ledger: dict, key: str) -> int:
    value = ledger.get(key)
    if not skill_evals.positive_int(value):
        raise Unavailable(f'ledger {key} must be a positive integer')
    return value


def _string_list(value, what: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise Unavailable(f'ledger {what} must be a list of strings')
    return value


def load_ledger(path: Path = LEDGER) -> dict:
    try:
        ledger = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise Unavailable(f'cannot read {path.name}: {error}') from error
    if not isinstance(ledger, dict) or ledger.get('schema') != 'honua.ga-capabilities/v1':
        raise Unavailable(f'{path.name} is not a honua.ga-capabilities/v1 ledger')
    if set(ledger) != LEDGER_KEYS:
        raise Unavailable(f'{path.name} keys must be exactly {sorted(LEDGER_KEYS)}')
    _positive_int(ledger, 'minProvingTests')
    _positive_int(ledger, 'interopMaxAgeDays')
    for key in ('nonGaStatuses', 'protocolCategories', 'aiCategories'):
        _string_list(ledger[key], key)
    try:
        ledger['securityTestRegex'] = re.compile(ledger['securityTestPattern'], re.IGNORECASE)
    except (TypeError, re.error) as error:
        raise Unavailable(f'ledger securityTestPattern is invalid: {error}') from error
    evaluations = ledger['evaluations']
    if not isinstance(evaluations, dict):
        raise Unavailable('ledger evaluations must map capability keys to references')
    for key, refs in evaluations.items():
        _string_list(refs, f'evaluations[{key}]')
    try:
        skill_evals.check_policy(ledger['skillEvaluations'])
    except skill_evals.PolicyError as error:
        raise Unavailable(str(error)) from error
    return ledger


def promise_rows(path: Path = CONTRACT) -> set[str]:
    return {row['id'] for row in json.loads(path.read_text())['rows']}


def read_json(checkout: Path, relative: str) -> dict:
    try:
        document = json.loads((checkout / relative).read_text())
    except (OSError, ValueError) as error:
        raise Unavailable(f'cannot read {relative} at the candidate: {error}') from error
    if not isinstance(document, dict):
        raise Unavailable(f'{relative} at the candidate is not a JSON object')
    return document


def _counts(value) -> bool:
    return isinstance(value, dict) and all(type(count) is int and count >= 0 for count in value.values())


def _objects(value) -> bool:
    return isinstance(value, list) and all(isinstance(item, dict) for item in value)


def well_formed(entry) -> bool:
    """An entry every criterion can judge: each field a check reads has its matrix type."""
    if not isinstance(entry, dict):
        return False
    named = all(isinstance(entry.get(field), str) and entry[field] for field in ('key', 'category'))
    proving = type(entry.get('provingTestCount')) is int and entry['provingTestCount'] >= 0
    labels = _optional(entry, 'noSurface', dict) and _optional(entry, 'status', str)
    return (named and proving and labels and _counts(entry.get('maturity'))
            and _objects(entry.get('cite')) and _objects(entry.get('interop')))


def _optional(entry: dict, field: str, kind: type) -> bool:
    """Present, and either null or a non-empty value of the matrix's type for that field."""
    return field in entry and (entry[field] is None or (isinstance(entry[field], kind) and bool(entry[field])))


def ga_corpus(matrix: dict, ledger: dict) -> list[dict]:
    entries = matrix.get('capabilities')
    if not isinstance(entries, list):
        raise Unavailable('capability matrix has no capabilities list')
    malformed = [index for index, entry in enumerate(entries) if not well_formed(entry)]
    if malformed:
        raise Unavailable(f'capability matrix entries {malformed[:10]} lack a well-formed key, category, provingTestCount, maturity, status, noSurface, cite or interop')
    excluded = ledger['nonGaStatuses']
    corpus = [entry for entry in entries if not entry['noSurface']
              and capability_is_implemented(entry, excluded)]
    if not corpus:
        raise Unavailable('capability matrix has no GA capability; refusing a vacuous pass')
    return corpus


def _catalog_entry(entry) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get('capability'), str):
        return False
    names = entry.get('proving_tests')
    return isinstance(names, list) and all(isinstance(name, str) and name for name in names)


def tests_by_capability(catalog: dict) -> dict[str, set[str]]:
    entries = catalog.get('entries')
    if not isinstance(entries, list):
        raise Unavailable('feature catalog has no entries list')
    malformed = [index for index, entry in enumerate(entries) if not _catalog_entry(entry)]
    if malformed:
        raise Unavailable(f'feature catalog entries {malformed[:10]} lack a capability or a proving_tests list')
    tests: dict[str, set[str]] = {}
    for entry in entries:
        tests.setdefault(entry['capability'], set()).update(entry['proving_tests'])
    return tests


def proving_gap(entry: dict, ledger: dict) -> str | None:
    count = entry.get('provingTestCount') or 0
    floor = ledger['minProvingTests']
    return None if count >= floor else f'provingTestCount {count} is below the floor {floor}'


def security_tests(entry: dict, tests: dict[str, set[str]], ledger: dict) -> list[str]:
    pattern = ledger['securityTestRegex']
    return sorted(name for name in tests.get(entry['key'], ()) if pattern.search(name))


def protocol_facing(entry: dict, ledger: dict) -> bool:
    return bool(entry.get('category') in ledger['protocolCategories']
                or entry.get('cite') or entry.get('interop'))


def newest_interop(entry: dict) -> dt.datetime | None:
    """Newest green result: the matrix marks a failed or out-of-window envelope `stale`."""
    freshness = [lane.get('freshness') or {} for lane in entry.get('interop') or []
                 if isinstance(lane, dict)]
    dates = [instant(seen.get('runDate')) for seen in freshness if seen.get('state') == 'fresh']
    dates = [date for date in dates if date is not None]
    return max(dates) if dates else None


def interop_gap(entry: dict, ledger: dict, now: dt.datetime) -> str | None:
    if not protocol_facing(entry, ledger):
        return None
    if not entry.get('interop'):
        return 'protocol-facing capability has no client-interop lane'
    newest = newest_interop(entry)
    limit = ledger['interopMaxAgeDays']
    if newest is None:
        return 'no client-interop lane has a passing result'
    if newest > now or now - newest > dt.timedelta(days=limit):
        age = (now - newest).days
        return f'newest client-interop result is {age} days old (limit {limit})'
    return None


def interop_observed_at(entry: dict, ledger: dict) -> str | None:
    newest = newest_interop(entry) if protocol_facing(entry, ledger) else None
    return stamp(newest) if newest else None


def source_observed_at(verdict, now: dt.datetime) -> str:
    """Oldest evidence the verdict relies on; admission re-checks its 7-day window."""
    dates = [result['interopObservedAt'] for result in verdict.capabilities if result['interopObservedAt']]
    dates += [result['citeObservedAt'] for result in verdict.capabilities if result.get('citeObservedAt')]
    dates += [result['evaluationObservedAt'] for result in verdict.capabilities if result.get('evaluationObservedAt')]
    dates += [row['observedAt'] for row in verdict.skills if row['observedAt']]
    return min(dates, key=instant) if dates else stamp(now)


def _full_pass(suite) -> bool:
    """Every test of a non-empty suite passed and the rate agrees; anything else is a gap."""
    if not isinstance(suite, dict):
        return False
    rate, passed, total = suite.get('passRate'), suite.get('passed'), suite.get('total')
    counts = type(passed) is int and type(total) is int and 0 < total == passed
    return counts and type(rate) in (int, float) and rate == FULL_PASS_RATE


def cite_gap(entry: dict) -> str | None:
    short = [suite for suite in entry.get('cite') or [] if not _full_pass(suite)]
    if not short:
        return None
    names = ', '.join(f"{suite.get('suite')} {suite.get('passRate')}%" if isinstance(suite, dict)
                      else repr(suite) for suite in short)
    return f'CITE suite below 100%: {names}'


def evaluation_resolves(ref: str, rows: set[str]) -> bool:
    kind, _, target = ref.partition(':')
    if kind == 'promise':
        return target in rows
    if kind == 'path':
        return skill_evals.repo_file(ROOT, target)
    return False


def evaluation_gap(entry: dict, ledger: dict, evidence: EvaluationEvidence) -> str | None:
    if entry.get('category') not in ledger['aiCategories']:
        return None
    refs = ledger['evaluations'].get(entry['key'], [])
    if not refs:
        return 'AI capability declares no evaluation'
    broken = [ref for ref in refs if not evaluation_resolves(ref, evidence.rows)]
    if broken:
        return f"evaluation does not resolve: {', '.join(broken)}"
    unproven = [f'{ref} ({evaluation_receipts.outcome_status(evidence.outcomes.get(ref), evidence.now)})'
                for ref in refs
                if not evaluation_receipts.outcome_passed(evidence.outcomes.get(ref), evidence.now)]
    return f"evaluation has no passing candidate receipt: {', '.join(unproven)}" if unproven else None


def evaluation_observed_at(entry: dict, ledger: dict, evidence: EvaluationEvidence) -> str | None:
    if entry.get('category') not in ledger['aiCategories']:
        return None
    refs = ledger['evaluations'].get(entry['key'], [])
    if not refs or not all(evaluation_resolves(ref, evidence.rows)
                           and evaluation_receipts.outcome_passed(evidence.outcomes.get(ref), evidence.now)
                           for ref in refs):
        return None
    return min((evidence.outcomes[ref]['observedAt'] for ref in refs), key=instant)


def evaluate_capability(entry: dict, context: tuple) -> dict:
    tests, ledger, evidence, now, nightly = context
    found = security_tests(entry, tests, ledger)
    gaps = {
        'proving': proving_gap(entry, ledger),
        'security': None if found else 'no security test among the proving tests',
        'interop': interop_gap(entry, ledger, now),
        'cite': cite_gap(entry),
        'evaluation': evaluation_gap(entry, ledger, evidence),
    }
    return {
        'key': entry.get('key'), 'displayName': entry.get('displayName'),
        'category': entry.get('category'), 'provingTests': entry.get('provingTestCount') or 0,
        'securityTests': len(found), 'protocolFacing': protocol_facing(entry, ledger),
        'interopObservedAt': interop_observed_at(entry, ledger),
        'evaluationObservedAt': evaluation_observed_at(entry, ledger, evidence),
        **({'nightlyObservations': nightly_capabilities.observations(entry),
            'citeObservedAt': nightly_capabilities.cite_observed_at(entry)} if nightly else {}),
        'gaps': {criterion: detail for criterion, detail in gaps.items() if detail},
    }


def evaluate(files: CandidateFiles, ledger: dict, now: dt.datetime) -> list[dict]:
    matrix = nightly_capabilities.assess(files.matrix, now)
    evidence = EvaluationEvidence(promise_rows(), files.evaluation_outcomes or {}, now)
    context = (tests_by_capability(files.catalog), ledger, evidence, now, 'nightlyEvidence' in matrix)
    corpus = ga_corpus(matrix, ledger)
    return [evaluate_capability(entry, context) for entry in sorted(corpus, key=lambda e: e['key'])]


def totals(verdict: Verdict) -> dict:
    criteria = ('proving', 'security', 'interop', 'cite', 'evaluation')
    results = verdict.capabilities
    return {
        'gaCapabilities': len(results),
        'capabilitiesFailing': sum(1 for result in results if result['gaps']),
        **{f'missing{name.capitalize()}': sum(1 for result in results if name in result['gaps'])
           for name in criteria},
        'shippedSkills': len(verdict.skills),
        'skillsFailing': sum(1 for row in verdict.skills if row['gap']),
    }


def failing(counts: dict) -> bool:
    return counts['capabilitiesFailing'] > 0 or counts['skillsFailing'] > 0


def stamp(moment: dt.datetime) -> str:
    return moment.isoformat().replace('+00:00', 'Z')


def findings(verdict: Verdict) -> list[str]:
    skills = [f"skill {row['skill']}: {row['gap']}" for row in verdict.skills if row['gap']]
    return skills + [f"{result['key']}: {criterion}: {detail}"
                     for result in verdict.capabilities for criterion, detail in result['gaps'].items()]


def receipt(candidate, verdict: Verdict, now: dt.datetime) -> dict:
    counts = totals(verdict)
    return {
        'schema': 'honua.release-promise-receipt/v1',
        'row': ROW,
        'status': 'FAIL' if failing(counts) else 'PASS',
        'serverSha': candidate.server_sha,
        'imageDigest': candidate.server_digest,
        'platformLockDigest': candidate.platform_lock,
        'observedAt': stamp(now),
        'sourceObservedAt': source_observed_at(verdict, now),
        'assertions': counts,
        'findings': findings(verdict)[:SHOWN_FINDINGS],
    }


def skill_lines(verdict: Verdict) -> list[str]:
    counts = totals(verdict)
    lines = ['', f"{counts['skillsFailing']} of {counts['shippedSkills']} shipped skills lack a passing "
             'with/without evaluation.', '', '| Skill | Missing |', '|---|---|']
    return lines + [f"| `{row['skill']}` | {row['gap'] or 'none'} |" for row in verdict.skills]


def summary(verdict: Verdict, server_sha: str) -> str:
    counts, results = totals(verdict), verdict.capabilities
    lines = [f'## GA capability gate at `{server_sha}`', '',
             f"{counts['capabilitiesFailing']} of {counts['gaCapabilities']} GA capabilities lack proof "
             f"(proving {counts['missingProving']}, security {counts['missingSecurity']}, "
             f"interop {counts['missingInterop']}, CITE {counts['missingCite']}, "
             f"evaluation {counts['missingEvaluation']}).", '',
             '| Capability | Category | Proving | Security | Missing |', '|---|---|---|---|---|']
    for result in results:
        missing = '; '.join(f'{name}: {detail}' for name, detail in result['gaps'].items()) or 'none'
        lines.append(f"| `{result['key']}` | {result['category']} | {result['provingTests']} "
                     f"| {result['securityTests']} | {missing} |")
    return '\n'.join(lines + skill_lines(verdict)) + '\n'


def head_sha(checkout: Path) -> str:
    try:
        return subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'],
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return 'unknown'


def _receipts_dir(configured: Path | None) -> Path | None:
    if configured is not None:
        return configured
    raw = os.environ.get('EVALUATION_RECEIPTS_DIR', '').strip()
    return Path(raw) if raw else None


def _verdict(checkout: Path, candidate, context: tuple) -> Verdict:
    now, receipts_dir = context
    ledger = load_ledger()
    source = evaluation_receipts.ReceiptSource(ROOT, receipts_dir, os.environ.get('GH_TOKEN', ''))
    try:
        outcomes = evaluation_receipts.collect_outcomes(ledger, candidate, (now, source, CONTRACT))
    except ValueError as error:
        raise Unavailable(str(error)) from error
    files = CandidateFiles(read_json(checkout, MATRIX), read_json(checkout, CATALOG), outcomes)
    skills = skill_evals.evaluate_skills(
        checkout, skill_evals.SkillContext(ledger['skillEvaluations'], ROOT, now))
    return Verdict(evaluate(files, ledger, now), skills)


def _diagnostic_candidate(checkout: Path):
    try:
        candidate = source_facts.candidate_from_environment()
    except source_facts.FactsUnavailable:
        return None
    return candidate if head_sha(checkout) == candidate.server_sha else None


def diagnose(checkout: Path, now: dt.datetime, receipts_dir: Path | None = None) -> tuple[Verdict, None]:
    return _verdict(checkout, _diagnostic_candidate(checkout), (now, receipts_dir)), None


def certify(checkout: Path, now: dt.datetime, receipts_dir: Path | None = None) -> tuple[Verdict, dict]:
    candidate = source_facts.candidate_from_environment()
    source_facts.require_candidate_checkout(checkout, candidate)
    verdict = _verdict(checkout, candidate, (now, receipts_dir))
    return verdict, receipt(candidate, verdict, now)


def write_outputs(verdict: Verdict, document: dict | None, server_sha: str) -> None:
    REPORT.write_text(json.dumps({'serverSha': server_sha, 'totals': totals(verdict),
                                  'capabilities': verdict.capabilities, 'skills': verdict.skills},
                                 indent=2) + '\n')
    if document is not None:
        RECEIPT.write_text(json.dumps(document, indent=2) + '\n')
    text = summary(verdict, server_sha)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as handle:
            handle.write(text)
    print(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--diagnostic', action='store_true',
                        help='report only; never writes a promise receipt')
    parser.add_argument('--receipts-dir', type=Path, default=None,
                        help='directory of candidate evaluation receipts')
    args = parser.parse_args(argv)
    RECEIPT.unlink(missing_ok=True)
    checkout = Path(os.environ.get('SERVER_CHECKOUT', 'server'))
    now = dt.datetime.now(dt.timezone.utc)
    try:
        verdict, document = (diagnose if args.diagnostic else certify)(
            checkout, now, _receipts_dir(args.receipts_dir))
    except (Unavailable, source_facts.FactsUnavailable, OSError, ValueError, KeyError,
            subprocess.CalledProcessError) as error:
        print(f'GA capability gate unavailable: {error}', file=sys.stderr)
        return 1
    write_outputs(verdict, document, head_sha(checkout))
    return 1 if failing(totals(verdict)) else 0


if __name__ == '__main__':
    raise SystemExit(main())
