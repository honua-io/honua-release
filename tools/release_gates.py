#!/usr/bin/env python3
"""One verdict for one release candidate, from the six release gates.

The plan (certification/release-gates.v1.json) names every case; evidence only answers for planned cases. A case is
proven by passing evidence that names this candidate from a job that succeeded. A case nobody can run yet, that
nobody ran for this candidate, or whose live run was not requested, is not proven. Everything else is red. Only a
release with every case proven is green; the previous-image case may instead say `no-earlier-release` when the
candidate lock names no previous release.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import sys
from typing import Callable

from candidate_lock_file import GATE_PLAN, LOCK_NAME, PLATFORM_LOCK_NAME, RELEASE_PROMISE, ROOT, sha256
from commit_evidence import CASE_RESULTS_SCHEMA, NO_EARLIER_RELEASE, NOT_RUN, PREVIOUS_IMAGE_CASE
import release_promise_v2 as promise

PLAN_SCHEMA = 'honua.release-gate-plan/v1'
RESULT_SCHEMA = 'honua.gate-result/v1'
VERDICT_SCHEMA = 'honua.release-gates-verdict/v1'
GATE_IDS = ('installs', 'serves', 'runs-itself', 'safe-to-change', 'agent-operates', 'agent-builds')
PROVEN, RED, NOT_PROVEN = 'proven', 'red', 'not-proven'
BUILT, PLANNED = 'built', 'planned'
RUN_LINK = re.compile(r'https://github\.com/honua-io/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*')


class EvidenceError(ValueError):
    """The evidence cannot answer for any case of this candidate."""


class NotRunError(EvidenceError):
    """The producer looked for this case's test and found that nobody ran it for this candidate."""


class NoEarlierReleaseError(EvidenceError):
    """The candidate lock names no previous release, so the previous-image case has nothing to run."""


@dataclass(frozen=True)
class Round:
    """What one driver run left behind: its verified locks, its jobs' results and its evidence directory."""
    lock: bytes
    platform_lock: bytes
    release_promise: dict
    jobs: dict
    evidence: Path
    live_aws: bool
    run_url: str

    @property
    def lock_sha256(self) -> str:
        return sha256(self.lock)

    @property
    def locks_no_previous_release(self) -> bool:
        return json.loads(self.lock)['previousRelease'] is None

    def job_result(self, producer: str) -> str:
        job = self.jobs.get(producer)
        return str(job.get('result') or 'missing') if isinstance(job, dict) else 'missing'

    def document(self, producer: str, name: str) -> dict:
        path = self.evidence / producer / name
        try:
            document = json.loads(path.read_bytes())
        except (OSError, ValueError) as error:
            raise EvidenceError(f'no readable {name}: {type(error).__name__}') from error
        if not isinstance(document, dict):
            raise EvidenceError(f'{name} is not a JSON object')
        return document


@dataclass(frozen=True)
class Question:
    """One planned case, and every case planned for the same producer."""
    case: str
    producer: str
    planned: frozenset


@dataclass(frozen=True)
class CaseEvidence:
    """What a producer reported for one case. `problem` is None only when the case passed."""
    problem: str | None
    sources: list = field(default_factory=list)
    unproven: str | None = None


def _promise_row(case: str, released: Round) -> dict:
    return next(row for row in released.release_promise['rows'] if row['id'] == case)


def _promise_receipt(question: Question, released: Round) -> CaseEvidence:
    receipt = released.document(question.producer, f'{question.case}.json')
    candidate = promise.Candidate.from_lock(released.platform_lock)
    row = _promise_row(question.case, released)
    counted = row['producer']['state'] == BUILT
    return CaseEvidence(promise.receipt_problem(receipt, row, candidate), [released.run_url],
                        None if counted else 'passed, but the release promise does not count this row until it is built')


def _only_entry(entries: object, case: str) -> dict:
    found = [entry for entry in entries if isinstance(entry, dict) and entry.get('id') == case] \
        if isinstance(entries, list) else []
    if len(found) != 1:
        raise EvidenceError(f'{len(found)} results for this case')
    return found[0]


def _promise_report(question: Question, released: Round) -> CaseEvidence:
    report = released.document(question.producer, 'release-promise-report.json')
    if report.get('schema') != promise.REPORT_SCHEMA:
        raise EvidenceError('the release promise report has another schema')
    if report.get('candidateId') != sha256(released.platform_lock):
        raise EvidenceError('the release promise report judges another candidate')
    row = _only_entry(report.get('rows'), question.case)
    runs = row.get('runs')
    if row.get('status') == promise.NOT_RUN:
        raise NotRunError(str(row.get('reason')))
    if row.get('status') != 'PASS':
        return CaseEvidence(f'{row.get("status")}: {row.get("reason", "no reason given")}')
    if not isinstance(runs, list) or not runs or not all(isinstance(run, str) for run in runs):
        return CaseEvidence('the passing row names no run')
    return CaseEvidence(None, runs)


def _case_results(question: Question, released: Round) -> CaseEvidence:
    results = released.document(question.producer, 'case-results.json')
    if results.get('schema') != CASE_RESULTS_SCHEMA or results.get('producer') != question.producer:
        raise EvidenceError(f'case-results.json is not a {CASE_RESULTS_SCHEMA} document from {question.producer}')
    if results.get('candidateLockSha256') != released.lock_sha256:
        raise EvidenceError('the case results name another candidate')
    entry = _only_entry(results.get('cases'), question.case)
    if unplanned := {str(item.get('id')) for item in results['cases'] if isinstance(item, dict)} - question.planned:
        raise EvidenceError(f'results for cases no gate plans: {sorted(unplanned)}')
    if entry.get('status') == NOT_RUN:
        raise NotRunError(str(entry.get('detail')))
    if entry.get('status') == NO_EARLIER_RELEASE and question.case == PREVIOUS_IMAGE_CASE \
            and released.locks_no_previous_release:
        raise NoEarlierReleaseError(str(entry.get('detail')))
    if entry.get('status') != 'passed':
        return CaseEvidence(f'{entry.get("status")}: {entry.get("detail") or "no detail given"}')
    if not RUN_LINK.fullmatch(str(entry.get('evidence'))):
        return CaseEvidence('the passing case links no workflow run as its evidence')
    return CaseEvidence(None, [entry['evidence']])


READERS: dict[str, Callable[[Question, Round], CaseEvidence]] = {
    'promise-receipts': _promise_receipt, 'promise-report': _promise_report, 'case-results': _case_results}


def _producer_problems(name: str, producer: dict) -> list[str]:
    problems = []
    if producer.get('state') not in (BUILT, PLANNED) or producer.get('evidence') not in READERS \
            or type(producer.get('liveAws')) is not bool:
        problems.append(f'producer {name}: state, evidence and liveAws are required')
    if (producer.get('state') == PLANNED) != bool(producer.get('missing')):
        problems.append(f'producer {name}: exactly the planned producers say what is missing')
    return problems


def plan_problems(plan: dict) -> list[str]:
    if plan.get('schema') != PLAN_SCHEMA:
        return [f'the gate plan must declare schema {PLAN_SCHEMA}']
    producers, gates = plan['producers'], plan['gates']
    problems = [problem for name, producer in producers.items() for problem in _producer_problems(name, producer)]
    if tuple(gate['id'] for gate in gates) != GATE_IDS:
        problems.append(f'the gates must be exactly {list(GATE_IDS)}')
    problems += [f'gate {gate["id"]} plans no case' for gate in gates if not gate['cases']]
    cases = [case for gate in gates for case in gate['cases']]
    if len({case['id'] for case in cases}) != len(cases):
        problems.append('a case is planned twice')
    problems += [f'case {case["id"]}: unknown producer {case["producer"]}' for case in cases
                 if case['producer'] not in producers]
    return problems


def load_plan(content: bytes) -> dict:
    plan = json.loads(content)
    if problems := plan_problems(plan):
        raise ValueError('; '.join(problems))
    return plan


def _judge_case(question: Question, producer: dict, released: Round) -> dict:
    """`receipt` stays null until gates sign receipts; the field is part of the shape so adding one changes nothing."""
    name = question.producer
    judged = {'id': question.case, 'producer': name, 'executed': False, 'status': NOT_PROVEN, 'sources': [],
              'receipt': None}
    if producer['state'] != BUILT:
        return {**judged, 'reason': f'not implemented: {producer["missing"]}'}
    if producer['liveAws'] and not released.live_aws:
        return {**judged, 'reason': 'needs live AWS, which this run did not request'}
    job = released.job_result(name)
    try:
        evidence = READERS[producer['evidence']](question, released)
    except EvidenceError as error:
        if isinstance(error, NotRunError) and job == 'success' and not producer['liveAws']:
            return {**judged, 'reason': f'not run: {error}'}
        if isinstance(error, NoEarlierReleaseError) and job == 'success':
            return {**judged, 'status': NO_EARLIER_RELEASE, 'reason': str(error)}
        return {**judged, 'status': RED, 'reason': f'{name} finished {job}: {error}'}
    judged |= {'executed': True, 'sources': evidence.sources}
    if evidence.problem is not None:
        return {**judged, 'status': RED, 'reason': evidence.problem}
    if job != 'success':
        return {**judged, 'status': RED, 'reason': f'the case passed but {name} finished {job}'}
    if evidence.unproven is not None:
        return {**judged, 'reason': evidence.unproven}
    return {**judged, 'status': PROVEN, 'reason': 'passed'}


def _combined(statuses: list[str]) -> str:
    if RED in statuses:
        return RED
    return PROVEN if PROVEN in statuses and set(statuses) <= {PROVEN, NO_EARLIER_RELEASE} else NOT_PROVEN


def _planned_for(producer: str, plan: dict) -> frozenset:
    return frozenset(case['id'] for gate in plan['gates'] for case in gate['cases'] if case['producer'] == producer)


def judge_gate(gate: dict, plan: dict, released: Round) -> dict:
    cases = [_judge_case(Question(case['id'], case['producer'], _planned_for(case['producer'], plan)),
                         plan['producers'][case['producer']], released) for case in gate['cases']]
    return {'schema': RESULT_SCHEMA, 'gate': gate['id'], 'promise': gate['promise'],
            'candidateLockSha256': released.lock_sha256, 'status': _combined([case['status'] for case in cases]),
            'planned': len(cases), 'executed': sum(case['executed'] for case in cases),
            'proven': sum(case['status'] == PROVEN for case in cases), 'cases': cases, 'receipt': None}


def judge(plan: dict, released: Round) -> dict:
    gates = [judge_gate(gate, plan, released) for gate in plan['gates']]
    lock = json.loads(released.lock)
    return {'schema': VERDICT_SCHEMA, 'verdict': _combined([gate['status'] for gate in gates]),
            'candidateLockSha256': released.lock_sha256, 'platformRelease': lock['platformRelease'],
            'liveAws': released.live_aws, 'run': released.run_url, 'problems': [], 'gates': gates}


def refused(problem: str) -> dict:
    """The verdict of a run that has no candidate to judge."""
    return {'schema': VERDICT_SCHEMA, 'verdict': RED, 'candidateLockSha256': None, 'platformRelease': None,
            'liveAws': False, 'run': None, 'problems': [problem],
            'gates': [{'schema': RESULT_SCHEMA, 'gate': gate, 'status': RED, 'planned': 0, 'executed': 0, 'proven': 0,
                       'cases': [], 'receipt': None} for gate in GATE_IDS]}


def render_markdown(verdict: dict) -> str:
    lines = [f'# Release gates: {verdict["verdict"]}', '', f'Candidate lock `{verdict["candidateLockSha256"]}`', '']
    lines += [f'- {problem}' for problem in verdict['problems']]
    lines += ['', '| Gate | Status | Proven | Planned |', '|---|---|---|---|']
    lines += [f'| {gate["gate"]} | {gate["status"]} | {gate["proven"]} | {gate["planned"]} |'
              for gate in verdict['gates']]
    unproven = [(gate['gate'], case) for gate in verdict['gates'] for case in gate['cases'] if case['status'] != PROVEN]
    if unproven:
        lines += ['', '| Gate | Case | Status | Reason |', '|---|---|---|---|']
        lines += [f'| {gate} | {case["id"]} | {case["status"]} | {_cell(case["reason"])} |' for gate, case in unproven]
    return '\n'.join(lines) + '\n'


def _cell(text: str) -> str:
    return ' '.join(text.replace('|', '/').split())[:300]


def _round(arguments: argparse.Namespace) -> Round:
    lock = (arguments.locks / LOCK_NAME).read_bytes()
    platform_lock = (arguments.locks / PLATFORM_LOCK_NAME).read_bytes()
    if sha256(lock) != arguments.lock_sha256:
        raise ValueError('the candidate lock is not the one this run verified')
    document = json.loads(lock)
    if document['platformLockSha256'] != sha256(platform_lock):
        raise ValueError('the platform lock is not the one the candidate lock names')
    for field_name, path in (('gatePlanSha256', arguments.plan), ('releasePromiseSha256', arguments.promise)):
        if document[field_name] != sha256(path.read_bytes()):
            raise ValueError(f'{path.name} is not the one the candidate lock names')
    return Round(lock, platform_lock, promise.load_contract(arguments.promise), json.loads(os.environ['JOBS']),
                 arguments.evidence, os.environ.get('LIVE_AWS') == 'true', os.environ['RUN_URL'])


def _judge_run(arguments: argparse.Namespace) -> dict:
    """A re-run keeps the first attempt's evidence beside new results, so only a first attempt is judged."""
    if os.environ.get('GITHUB_RUN_ATTEMPT') != '1':
        return refused('a re-run cannot be judged: dispatch the driver again')
    try:
        return judge(load_plan(arguments.plan.read_bytes()), _round(arguments))
    except (OSError, ValueError, KeyError, TypeError) as error:
        return refused(f'no candidate to judge: {type(error).__name__}: {error}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--locks', type=Path, required=True, help='directory candidate_lock_file.py verify wrote')
    parser.add_argument('--lock-sha256', required=True, help='the digest the verifying job reported')
    parser.add_argument('--evidence', type=Path, required=True, help='one directory per producer')
    parser.add_argument('--plan', type=Path, default=ROOT / GATE_PLAN)
    parser.add_argument('--promise', type=Path, default=ROOT / RELEASE_PROMISE)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--summary', type=Path, help='append the verdict as Markdown')
    arguments = parser.parse_args(argv)
    verdict = _judge_run(arguments)
    arguments.out.write_text(json.dumps(verdict, indent=2) + '\n', encoding='utf-8')
    markdown = render_markdown(verdict)
    if arguments.summary:
        with arguments.summary.open('a', encoding='utf-8') as stream:
            stream.write(markdown)
    print(markdown)
    return 0 if verdict['verdict'] == PROVEN else 1


if __name__ == '__main__':
    sys.exit(main())
