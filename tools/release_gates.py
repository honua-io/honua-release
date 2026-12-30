#!/usr/bin/env python3
"""One verdict for one release candidate, from the six release gates.

The plan (certification/release-gates.v1.json) names every case; evidence only answers for planned cases. A case is
proven by passing evidence that names this candidate from a job that succeeded. A case nobody can run yet, that
nobody ran for this candidate, or whose live run was not requested, is not proven. Everything else is red. Only a
release with every case proven is green; the previous-image case may instead say `no-earlier-release` when the
candidate lock names no previous release. A case that failed in an earlier run for the server stays red, unless
attempt_rule.py allows the one retry that followed it.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
from typing import Callable

from candidate_lock_file import GATE_PLAN, LOCK_NAME, PLATFORM_LOCK_NAME, RELEASE_PROMISE, ROOT, sha256
from commit_evidence import CASE_RESULTS_SCHEMA, NO_EARLIER_RELEASE, NOT_RUN, PREVIOUS_IMAGE_CASE
from fault_proof import proof_problems
from fault_rule import rule_problems, unready_problems
import live_suite_rules
import release_promise_v2 as promise
from ai_journey_eval.pass_rule import REQUIRED_MODELS, WAIVED_MODELS
import evidence_age
from attempt_rule import HISTORY_LIMITS, Attempt, outcome, refused_call_fault

PLAN_SCHEMA = 'honua.release-gate-plan/v1'
RESULT_SCHEMA = 'honua.gate-result/v1'
VERDICT_SCHEMA = 'honua.release-gates-verdict/v1'
GATE_IDS = ('installs', 'serves', 'runs-itself', 'safe-to-change', 'agent-operates', 'agent-builds')
PROVEN, RED, NOT_PROVEN = 'proven', 'red', 'not-proven'
BUILT, PLANNED = 'built', 'planned'
PLAN_FIELDS = frozenset({'schema', 'producers', 'gates'})
PRODUCER_FIELDS = frozenset({'state', 'evidence', 'liveAws', 'missing'}) | evidence_age.AGE_FIELDS
GATE_FIELDS = frozenset({'id', 'promise', 'cases'})
CASE_FIELDS = frozenset({'id', 'producer', 'missing', 'fault', 'limitation', 'suite'})
CASE_RESULTS_FIELDS = frozenset({'schema', 'producer', 'candidateLockSha256', 'cases'})
CASE_RESULT_FIELDS = frozenset({'id', 'status', 'detail', 'evidence', 'observedAt', 'problems', 'refusedCalls', 'proof', 'tested'})
RUN_LINK = re.compile(r'https://github\.com/honua-io/[A-Za-z0-9_.-]+/actions/runs/[1-9][0-9]*')


class EvidenceError(ValueError):
    """The evidence cannot answer for any case of this candidate."""


class NotRunError(EvidenceError):
    """The producer looked for this case's test and found that nobody ran it for this candidate."""


class NoEarlierReleaseError(EvidenceError):
    """The candidate lock names no previous release, so the previous-image case has nothing to run."""


@dataclass(frozen=True)
class History:
    """What driver_history.py read of the earlier live driver runs for the server, oldest first."""
    runs: tuple = ()
    not_counted: tuple = ()
    gaps: tuple = ()
    source_committed_at: str | None = None
    run_started_at: str | None = None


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
    history: History = History()
    now: dt.datetime = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc))

    @property
    def lock_sha256(self) -> str:
        return sha256(self.lock)

    @property
    def server(self) -> dict:
        """The server that the lock names, under the names that `boundTo` uses."""
        candidate = promise.Candidate.from_lock(self.platform_lock)
        return {evidence_age.SERVER_DIGEST: candidate.identities['serverDigest'], evidence_age.SOURCE_COMMIT: candidate.server_sha}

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
    """One planned case, every case planned for the same producer, what declares how old its evidence may be, and the fault
    rule it must meet."""
    case: str
    producer: str
    planned: frozenset
    age: dict
    fault_rule: dict | None = None


@dataclass(frozen=True)
class CaseEvidence:
    """What a producer reported for one case. `problem` is None only when the case passed."""
    problem: str | None
    sources: list = field(default_factory=list)
    unproven: str | None = None
    fault: str | None = None
    retries: list = field(default_factory=list)
    not_counted: list = field(default_factory=list)


def _promise_row(case: str, released: Round) -> dict:
    return next(row for row in released.release_promise['rows'] if row['id'] == case)


def _age_problem(observed_at: object, question: Question, released: Round) -> str | None:
    """Why evidence of this moment says nothing about the candidate now: it is not dated, expired, in the future, or from
    before the server's source commit existed."""
    observed, oldest = promise.instant(observed_at), evidence_age.oldest_allowed(question.age, released.now)
    if observed is None:
        return 'the evidence does not say when it was observed'
    if observed > released.now:
        return f'the evidence was observed at {observed_at}, in the future'
    if oldest is not None and observed < oldest:
        return f'the evidence was observed at {observed_at}, not in the last {question.age[evidence_age.EXPIRES]} days'
    committed = promise.instant(released.history.source_committed_at)
    if committed is None:
        return "nobody could read when the candidate's source commit was made"
    if observed < committed:
        return f"the evidence was observed at {observed_at}, before the candidate's source commit was made"
    return None


def _promise_receipt(question: Question, released: Round) -> CaseEvidence:
    receipt = released.document(question.producer, f'{question.case}.json')
    candidate = promise.Candidate.from_lock(released.platform_lock)
    row = _promise_row(question.case, released)
    counted = row['producer']['state'] == BUILT
    problem = promise.receipt_problem(receipt, row, candidate) or _age_problem(receipt.get('observedAt'), question, released)
    return CaseEvidence(problem, [released.run_url],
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
    runs, not_counted = row.get('runs'), row.get('notCounted') or []
    if row.get('status') == promise.NOT_RUN:
        raise NotRunError(str(row.get('reason')))
    if row.get('status') != 'PASS':
        return CaseEvidence(f'{row.get("status")}: {row.get("reason", "no reason given")}', not_counted=not_counted)
    if not isinstance(runs, list) or not runs or not all(isinstance(run, str) for run in runs):
        return CaseEvidence('the passing row names no run')
    if problem := _age_problem(row.get('observedAt'), question, released):
        return CaseEvidence(problem)
    retries = row.get('retries') or []
    return CaseEvidence(None, runs + [retry['failedRun'] for retry in retries], retries=retries,
                        not_counted=not_counted)


def _recorded_fault(entry: dict) -> str | None:
    """The refused AWS calls that explain everything the failed case says went wrong."""
    problems = entry.get('problems')
    if not isinstance(problems, list) or not problems:
        return None
    return refused_call_fault([entry.get('detail'), *problems], entry.get('refusedCalls'))


def _tested_problem(tested: object, question: Question, released: Round) -> str | None:
    """Why the result does not show that it tested the candidate's server. A bound result must name that server."""
    needed = evidence_age.SERVER_DIGEST if question.fault_rule else question.age.get(evidence_age.BOUND)
    if tested is None and needed is None:
        return None
    if not isinstance(tested, dict) or not tested or needed and needed not in tested:
        return f'the result does not name the {needed or "server"} it tested'
    others = {name: value for name, value in tested.items() if not value or value != released.server.get(name)}
    return f"the result tested {others}, which is not the candidate's server" if others else None


def _observation_problem(entry: dict, question: Question, released: Round) -> str | None:
    """Why what the passing case observed does not bear out that it passed."""
    if contradiction := entry.get('problems') or entry.get('refusedCalls'):
        return f'the passing case reports {contradiction}'
    if problem := _age_problem(entry.get('observedAt'), question, released) or _tested_problem(entry.get('tested'), question, released):
        return problem
    if not question.fault_rule:
        return 'the case has a proof, but the plan has no fault rule to judge it by' if 'proof' in entry else None
    window = promise.instant(released.history.run_started_at), released.now
    return '; '.join(proof_problems(question.fault_rule, entry.get('proof'), window)) or None


def _case_results(question: Question, released: Round) -> CaseEvidence:
    results = released.document(question.producer, 'case-results.json')
    if results.get('schema') != CASE_RESULTS_SCHEMA or results.get('producer') != question.producer:
        raise EvidenceError(f'case-results.json is not a {CASE_RESULTS_SCHEMA} document from {question.producer}')
    if results.get('candidateLockSha256') != released.lock_sha256:
        raise EvidenceError('the case results name another candidate')
    entry = _only_entry(results.get('cases'), question.case)
    if unknown := (set(results) - CASE_RESULTS_FIELDS) | (set(entry) - CASE_RESULT_FIELDS):
        raise EvidenceError(f'case-results.json has unknown fields {sorted(unknown)}')
    if unplanned := {str(item.get('id')) for item in results['cases'] if isinstance(item, dict)} - question.planned:
        raise EvidenceError(f'results for cases no gate plans: {sorted(unplanned)}')
    if entry.get('status') == NOT_RUN:
        raise NotRunError(str(entry.get('detail')))
    if entry.get('status') == NO_EARLIER_RELEASE and question.case == PREVIOUS_IMAGE_CASE \
            and released.locks_no_previous_release:
        raise NoEarlierReleaseError(str(entry.get('detail')))
    if entry.get('status') != 'passed':
        return CaseEvidence(f'{entry.get("status")}: {entry.get("detail") or "no detail given"}',
                            fault=_recorded_fault(entry))
    if problem := _observation_problem(entry, question, released):
        return CaseEvidence(problem)
    if not RUN_LINK.fullmatch(str(entry.get('evidence'))):
        return CaseEvidence('the passing case links no workflow run as its evidence')
    return CaseEvidence(None, [entry['evidence']])


READERS: dict[str, Callable[[Question, Round], CaseEvidence]] = {
    'promise-receipts': _promise_receipt, 'promise-report': _promise_report, 'case-results': _case_results}


def _unknown_fields(where: str, document: dict, known: frozenset) -> list[str]:
    unknown = sorted(set(document) - known)
    return [f'{where} has unknown fields {unknown}'] if unknown else []


def _age_declaration_problems(name: str, producer: dict) -> list[str]:
    """The rows of the release promise declare their own age, so a producer of such rows must not contradict them."""
    if producer.get('evidence') != 'case-results':
        contradicts = evidence_age.AGE_FIELDS & set(producer)
        return [f'producer {name}: its rows in the release promise say how old its evidence may be'] if contradicts else []
    if producer.get('liveAws') and evidence_age.BOUND in producer:
        return [f'producer {name}: a live result expires']
    return evidence_age.declaration_problems('producer', name, producer)


def _producer_problems(name: str, producer: dict) -> list[str]:
    problems = _unknown_fields(f'producer {name}', producer, PRODUCER_FIELDS)
    if producer.get('state') not in (BUILT, PLANNED) or producer.get('evidence') not in READERS \
            or type(producer.get('liveAws')) is not bool:
        problems.append(f'producer {name}: state, evidence and liveAws are required')
    if (producer.get('state') == PLANNED) != bool(producer.get('missing')):
        problems.append(f'producer {name}: exactly the planned producers say what is missing')
    return problems + _age_declaration_problems(name, producer)


def _case_problems(case: dict, producers: dict) -> list[str]:
    problems = _unknown_fields('it', case, CASE_FIELDS)
    if case['producer'] not in producers:
        return [*problems, f'unknown producer {case["producer"]}']
    problems += [f'{name} must be a text' for name in ('missing', 'limitation')
                 if name in case and not (isinstance(case[name], str) and case[name])]
    if 'fault' in case:
        if malformed := rule_problems(case['fault']):
            return problems + malformed
        if producers[case['producer']].get('evidence') != 'case-results':
            problems.append('only case results carry the proof a fault rule needs')
        problems += [] if 'missing' in case else unready_problems(case['fault'])
    return problems + live_suite_rules.case_problems(case)


def plan_problems(plan: dict) -> list[str]:
    if plan.get('schema') != PLAN_SCHEMA:
        return [f'the gate plan must declare schema {PLAN_SCHEMA}']
    producers, gates = plan['producers'], plan['gates']
    problems = [problem for name, producer in producers.items() for problem in _producer_problems(name, producer)]
    problems += _unknown_fields('the plan', plan, PLAN_FIELDS)
    for gate in gates:
        problems += _unknown_fields(f'gate {gate["id"]}', gate, GATE_FIELDS)
        problems += [f'case {case["id"]}: {problem}' for case in gate['cases'] for problem in _case_problems(case, producers)]
    if tuple(gate['id'] for gate in gates) != GATE_IDS:
        problems.append(f'the gates must be exactly {list(GATE_IDS)}')
    problems += [f'gate {gate["id"]} plans no case' for gate in gates if not gate['cases']]
    cases = [case for gate in gates for case in gate['cases']]
    if len({case['id'] for case in cases}) != len(cases):
        problems.append('a case is planned twice')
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
              'receipt': None, 'fault': None, 'retries': [], 'notCounted': []}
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
    judged |= {'executed': True, 'sources': evidence.sources, 'fault': evidence.fault, 'retries': evidence.retries,
               'notCounted': evidence.not_counted}
    if evidence.problem is not None:
        return {**judged, 'status': RED, 'reason': evidence.problem}
    if job != 'success':
        return {**judged, 'status': RED, 'reason': f'the case passed but {name} finished {job}'}
    if evidence.unproven is not None:
        return {**judged, 'reason': evidence.unproven}
    return {**judged, 'status': PROVEN, 'reason': 'passed'}


def _is_complete(verdict: dict | None) -> bool:
    return verdict is not None and not verdict['problems'] and all(gate['cases'] for gate in verdict['gates'])


def _started(producer: str, earlier: dict) -> bool:
    return any(job == producer or job.startswith(f'{producer} / ') for job in earlier['started'])


def _tested_nothing(plan: dict, history: History) -> list[dict]:
    """The earlier runs that began but reached no live producer, for a reader to check."""
    live = [name for name, producer in plan['producers'].items() if producer['liveAws']]
    return [{'run': earlier['run'], 'actor': earlier['actor'], 'reason': 'it ended before any live case started'}
            for earlier in history.runs if not _is_complete(earlier['verdict']) and not any(_started(name, earlier) for name in live)]


def _earlier_attempts(question: Question, history: History) -> list[Attempt]:
    """Every earlier live run that started the case's producer. A run without a complete verdict failed every such case."""
    attempts = []
    for earlier in history.runs:
        if not _is_complete(earlier['verdict']):
            attempts += [Attempt(earlier['run'], 'the run left no complete verdict')] if _started(question.producer, earlier) else []
            continue
        attempts += [Attempt(earlier['run'], case['reason'] if case['status'] == RED else None,
                             case['fault'])
                     for gate in earlier['verdict']['gates'] for case in gate['cases']
                     if case['id'] == question.case and case['status'] in (PROVEN, RED)]
    return attempts


def _with_earlier_attempts(question: Question, judged: dict, released: Round) -> dict:
    """A live case is proven by all its runs together. The other producers read the history of their runs themselves."""
    if judged['status'] != PROVEN:
        return judged
    together = outcome([*_earlier_attempts(question, released.history), Attempt(released.run_url)])
    if together.problem is not None:
        return {**judged, 'status': RED, 'reason': together.problem}
    retries = [together.retry] if together.retry else []
    return {**judged, 'retries': retries, 'sources': judged['sources'] + [retry['failedRun'] for retry in retries]}


def _combined(statuses: list[str]) -> str:
    if RED in statuses:
        return RED
    return PROVEN if PROVEN in statuses and set(statuses) <= {PROVEN, NO_EARLIER_RELEASE} else NOT_PROVEN


def _planned_for(producer: str, plan: dict) -> frozenset:
    return frozenset(case['id'] for gate in plan['gates'] for case in gate['cases'] if case['producer'] == producer)


def _judge_planned(case: dict, plan: dict, released: Round) -> dict:
    producer = plan['producers'][case['producer']]
    if 'missing' in case:
        producer = producer | {'state': PLANNED, 'missing': case['missing']}
    age = producer if producer['evidence'] == 'case-results' else _promise_row(case['id'], released)['producer']
    question = Question(case['id'], case['producer'], _planned_for(case['producer'], plan), age, case.get('fault'))
    judged = _judge_case(question, producer, released)
    return _with_earlier_attempts(question, judged, released) if producer['liveAws'] else judged


def judge_gate(gate: dict, plan: dict, released: Round) -> dict:
    cases = [_judge_planned(case, plan, released) for case in gate['cases']]
    return {'schema': RESULT_SCHEMA, 'gate': gate['id'], 'promise': gate['promise'],
            'candidateLockSha256': released.lock_sha256, 'status': _combined([case['status'] for case in cases]),
            'planned': len(cases), 'executed': sum(case['executed'] for case in cases),
            'proven': sum(case['status'] == PROVEN for case in cases), 'cases': cases, 'receipt': None}


def _limitations(plan: dict) -> list[str]:
    return [case['limitation'] for gate in plan['gates'] for case in gate['cases'] if 'limitation' in case]


def _blocking_limits(released: Round) -> list[str]:
    """What the release promise report says nobody has checked. Without a readable report nothing was."""
    try:
        return list(released.document('image-evidence', 'release-promise-report.json')['blockingLimits'])
    except (EvidenceError, KeyError, TypeError):
        return [promise.UNCHECKED_TESTERS]


def _waived_models() -> list[str]:
    counted = ', '.join(REQUIRED_MODELS)
    return [f'The agent evaluations count on {counted} only. {model} was {reason}.' for model, reason in WAIVED_MODELS.items()]


def judge(plan: dict, released: Round) -> dict:
    gates = [judge_gate(gate, plan, released) for gate in plan['gates']]
    lock = json.loads(released.lock)
    problems = [f'an earlier driver run may be missing: {gap}' for gap in released.history.gaps]
    status, blocking = RED if problems else _combined([gate['status'] for gate in gates]), _blocking_limits(released)
    if status == PROVEN and blocking:
        status, gates = NOT_PROVEN, [gate | {'status': NOT_PROVEN} for gate in gates]
    return {'schema': VERDICT_SCHEMA, 'verdict': status,
            'candidateLockSha256': released.lock_sha256, 'platformRelease': lock['platformRelease'],
            'liveAws': released.live_aws, 'run': released.run_url, 'problems': problems,
            'notCounted': [*released.history.not_counted, *_tested_nothing(plan, released.history)],
            'limits': [*HISTORY_LIMITS, *_waived_models(), *_limitations(plan)],
            'blockingLimits': blocking,
            'gates': gates}


def refused(problem: str) -> dict:
    """The verdict of a run that has no candidate to judge."""
    return {'schema': VERDICT_SCHEMA, 'verdict': RED, 'candidateLockSha256': None, 'platformRelease': None,
            'liveAws': False, 'run': None, 'problems': [problem], 'notCounted': [], 'limits': [], 'blockingLimits': [],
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
    retried = [(gate['gate'], case['id'], retry) for gate in verdict['gates'] for case in gate['cases']
               for retry in case['retries']]
    if retried:
        lines += ['', '| Gate | Retried case | Failed run | Fault | Retry |', '|---|---|---|---|---|']
        lines += [f'| {gate} | {case} | {retry["failedRun"]}: {_cell(retry["problem"])} | {_cell(retry["fault"])} | '
                  f'{retry["retryRun"]} |' for gate, case, retry in retried]
    ignored = {run['run']: run for run in [*verdict['notCounted'], *(
        run for gate in verdict['gates'] for case in gate['cases'] for run in case['notCounted'])]}
    if ignored:
        lines += ['', '| Run that does not count | Started by | Reason |', '|---|---|---|']
        lines += [f'| {run["run"]} | {_cell(str(run["actor"]))} | {_cell(run["reason"])} |' for run in ignored.values()]
    lines += [f'\nBlocking limit, no verdict can be green: {limit}.' for limit in verdict['blockingLimits']]
    lines += [f'\nLimit: {limit}' for limit in verdict['limits']]
    return '\n'.join(lines) + '\n'


def _cell(text: str) -> str:
    return ' '.join(text.replace('|', '/').split())[:300]


def _history(path: Path) -> History:
    found = json.loads(path.read_bytes())
    return History(tuple(found['runs']), tuple(found['notCounted']), tuple(found['gaps']), found.get('sourceCommittedAt'),
                   found.get('runStartedAt'))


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
                 arguments.evidence, os.environ.get('LIVE_AWS') == 'true', os.environ['RUN_URL'],
                 _history(arguments.earlier))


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
    parser.add_argument('--earlier', type=Path, required=True, help='what driver_history.py wrote')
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
