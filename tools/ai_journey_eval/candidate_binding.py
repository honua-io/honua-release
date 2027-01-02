"""Binds the report of finished campaigns to one candidate lock, as the evidence a release gate reads."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re

from ai_journey_eval.agents import AGENTS
from ai_journey_eval.journey import WITH_SKILL
from ai_journey_eval.pass_rule import PASS, SEALED
from candidate_lock_file import sha256
from commit_evidence import CASE_RESULTS_SCHEMA
from release_gates import RUN_LINK

CASE_RESULTS_FILE = 'case-results.json'
PRODUCER = 'agent-evals'
OPERATE_CASE, INSTALL_CASE = 'operate-eval', 'install-parameters-eval'
CASE_TASK_SETS = {OPERATE_CASE: 'operate.yaml', INSTALL_CASE: 'install-parameters.yaml'}
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def _case_of(plan: dict) -> str:
    return OPERATE_CASE if plan.get('serverImage') or plan.get('installedServer') else INSTALL_CASE


def _server_images(lock: dict) -> set[str]:
    """Every name of the candidate's server image: the digest of the index or of one platform, alone or with its repository."""
    names = set()
    for artifact in lock.get('components', {}).get('honua-server', {}).get('artifacts', []):
        if artifact.get('kind') != 'image':
            continue
        digests = {digest for digest in (artifact.get('digest'), *(artifact.get('platformDigests') or {}).values()) if digest}
        names |= digests | {f'{artifact["coordinate"]}@{digest}' for digest in digests if artifact.get('coordinate')}
    return names


def _detail(result: dict) -> str:
    if result['verdict'] == PASS:
        blocked = result['tasksBlockedByAServerFault']
        return f'not run because of a filed server fault: {", ".join(sorted(blocked))}' if blocked else ''
    if result['verdict'] == SEALED:
        return 'held-out tasks are still sealed'
    return '; '.join(result.get('problems') or [
        f'{model}: {"; ".join(entry["problems"])}' for model, entry in result['models'].items() if entry.get('problems')])


@dataclass(frozen=True)
class CandidateBinding:
    lock: bytes
    skill_sha256: str | None
    evidence_url: str | None

    def problems(self, plans: list[dict], seals: dict[str, str | None]) -> list[str]:
        """Why campaigns that ran these plans, with these digests of their trials, say nothing about this candidate."""
        return [*(f'{campaign} has no digest list, so its trials never finished or were changed' for campaign, seal in seals.items()
                  if seal is None),
                *('a campaign does not say when it started' for plan in plans if not plan.get('startedAt')),
                *self._candidate_problems(plans[0]), *self._skill_problems(plans), *self._evidence_problems(),
                *('a campaign was scored again after its trials' for plan in plans if plan.get('rescoredFrom'))]

    def write_case_results(self, directory: Path, plans: list[dict], result: dict) -> None:
        """The evidence is as old as the first of its campaigns, however late this report is made."""
        started = [plan.get('startedAt') for plan in plans]
        case = {'id': _case_of(plans[-1]), 'observedAt': min(started) if all(started) else None, 'status': 'passed' if result['verdict'] == PASS else 'failed',
                'detail': _detail(result), 'evidence': self.evidence_url or None}
        document = {'schema': CASE_RESULTS_SCHEMA, 'producer': PRODUCER, 'candidateLockSha256': sha256(self.lock),
                    'cases': [case]}
        (directory / CASE_RESULTS_FILE).write_text(json.dumps(document, indent=2) + '\n', encoding='utf-8')

    def _candidate_problems(self, plan: dict) -> list[str]:
        lock, case = json.loads(self.lock), _case_of(plan)
        problems = [f'models: {name} ran as {identifier}, which is not its approved model'
                    for name, identifier in plan['models'].items() if name not in AGENTS or identifier != AGENTS[name].model]
        shipped = Path(__file__).parent / 'tasks' / CASE_TASK_SETS[case]
        if plan.get('taskSetSha256') != sha256(shipped.read_bytes()):
            problems.append('taskSetSha256 does not match the shipped task set')
        if case == OPERATE_CASE and plan.get('serverImage') not in _server_images(lock):
            problems.append('serverImage does not match the candidate lock')
        template = lock.get('installer', {}).get('package', {}).get('templateSha256')
        if case == INSTALL_CASE and (not template or plan.get('templateSha256') != template):
            problems.append('templateSha256 does not match the candidate lock')
        return problems

    def _skill_problems(self, plans: list[dict]) -> list[str]:
        if not DIGEST.fullmatch(self.skill_sha256 or ''):
            return ['skillSha256 is required with --lock as a sha256:<64 hex> digest']
        treated = [plan for plan in plans if any(trial['arm'] == WITH_SKILL for trial in plan['planned'])]
        if any(plan.get('skillSha256') != self.skill_sha256 for plan in treated):
            return ['skillSha256 does not match the expected skill digest']
        return []

    def _evidence_problems(self) -> list[str]:
        if RUN_LINK.fullmatch(self.evidence_url or ''):
            return []
        return ['evidenceUrl is required with --lock and must be a honua-io Actions run URL']
