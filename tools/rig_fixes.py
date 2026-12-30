"""A fault in our own gate code is a rig fault once a later commit fixed it.

`certification/rig-fixes.v1.json` names the case, the failed run and the commit. The record counts only when the commit
came after the failed attempt, changed the code that produced it, and is part of every run that repeats it.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from typing import Sequence

from producer_code import changed_code

ROOT = Path(__file__).resolve().parents[1]
RECORDS = ROOT / 'certification' / 'rig-fixes.v1.json'
SCHEMA = 'honua.rig-fixes/v1'
RUN = re.compile(r'https://github\.com/honua-io/honua-release/actions/runs/[1-9][0-9]*(?:/attempts/[1-9][0-9]*)?')
COMMIT = re.compile(r'[0-9a-f]{40}')


@dataclass(frozen=True)
class Failure:
    """One failed attempt at a case: the commit it ran at and the workflow file that produced it."""
    case: str
    run: str
    commit: str
    workflow: str


@dataclass(frozen=True)
class RigFixes:
    commits: dict       # (case, failed run) -> the commit that fixed the gate
    root: Path = ROOT

    def fault(self, failure: Failure, repeated_at: Sequence[str]) -> str | None:
        """The fault this failure's record proves. `repeated_at` holds the commits of the runs that followed it."""
        fix = self.commits.get((failure.case, failure.run))
        if fix is None or fix == failure.commit or not self._contains(fix, failure.commit) \
                or not all(self._contains(commit, fix) for commit in (*repeated_at, 'HEAD')):
            return None
        changed = changed_code(self.root, failure.workflow, fix)
        if not changed:
            return None
        return f'gate code fixed by {self._git("show", "-s", "--format=%an", fix)} in {fix}: {", ".join(changed)}'

    def _contains(self, commit: str, ancestor: str) -> bool:
        return subprocess.run(['git', '-C', str(self.root), 'merge-base', '--is-ancestor', ancestor, commit],
                              capture_output=True).returncode == 0

    def _git(self, *arguments: str) -> str:
        return subprocess.run(['git', '-C', str(self.root), *arguments], capture_output=True, check=True,
                              text=True).stdout.strip()


def _is_record(fix: object) -> bool:
    return (isinstance(fix, dict) and set(fix) == {'case', 'failedRun', 'fixCommit'}
            and all(isinstance(value, str) for value in fix.values())
            and bool(fix['case'] and RUN.fullmatch(fix['failedRun']) and COMMIT.fullmatch(fix['fixCommit'])))


def load(path: Path = RECORDS, root: Path = ROOT) -> RigFixes:
    document = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(document, dict) or set(document) != {'schema', 'fixes'} or document['schema'] != SCHEMA \
            or not isinstance(document['fixes'], list) or not all(map(_is_record, document['fixes'])):
        raise ValueError(f'{path.name} must be a {SCHEMA} document whose fixes name case, failedRun and fixCommit only')
    commits = {(fix['case'], fix['failedRun']): fix['fixCommit'] for fix in document['fixes']}
    if len(commits) != len(document['fixes']):
        raise ValueError(f'{path.name} names one failed attempt of a case twice')
    return RigFixes(commits, root)
