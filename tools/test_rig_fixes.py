"""A record excuses a failure of our own gate code only when the named commit really repaired that code, once."""
from __future__ import annotations

import json
import subprocess

import pytest

from producer_code import Tree, changed_code, code_of
import rig_fixes
from rig_fixes import Failure

WORKFLOW = '.github/workflows/gate.yml'
RUN = 'https://github.com/honua-io/honua-release/actions/runs/1'
FILES = {WORKFLOW: 'run: python tools/check.py && pytest tools/test_check.py\n# tools/unused.py\n', 'tools/check.py': 'import helper\nLIMIT = 1\n',
         'tools/helper.py': 'def read(): ...\n', 'tools/unused.py': 'A = 1\n', 'tools/test_check.py': 'A = 1\n',
         'platform-manifest.yaml': 'a: 1\n'}


class Repository:
    def __init__(self, root):
        self.root = root
        self.git('init', '-q')
        self.commit(FILES)

    def git(self, *arguments: str) -> str:
        identity = ('-c', 'user.name=Someone', '-c', 'user.email=someone@example.org')
        return subprocess.run(['git', '-C', str(self.root), *identity, *arguments], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict) -> str:
        for name, content in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(content, encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'change')
        return self.git('rev-parse', 'HEAD')


@pytest.fixture
def repository(tmp_path) -> Repository:
    return Repository(tmp_path)


def fault(repository: Repository, failed: str, fix: str, repeated: list[str], case: str = 'cite') -> str | None:
    fixes = rig_fixes.RigFixes({('cite', RUN): fix}, repository.root)
    return fixes.fault(Failure(case, RUN, failed, WORKFLOW), repeated)


def test_a_later_commit_that_changed_the_gates_code_is_a_fault_and_says_who_and_what(repository):
    failed = repository.git('rev-parse', 'HEAD')
    fix = repository.commit({'tools/helper.py': 'def read(): return 1\n'})
    assert fault(repository, failed, fix, [fix]) == f'gate code fixed by Someone in {fix}: tools/helper.py'
    assert fault(repository, failed, fix, []) and fault(repository, failed, fix, [], 'another-case') is None


@pytest.mark.parametrize('path', ['tools/unused.py', 'tools/test_check.py', 'platform-manifest.yaml'])
def test_a_commit_that_changed_anything_else_is_not_a_fault(repository, path):
    failed = repository.git('rev-parse', 'HEAD')
    fix = repository.commit({path: 'b: 2\n'})
    assert fault(repository, failed, fix, [fix]) is None


def test_the_fix_must_come_after_the_failure_and_be_in_every_run_that_repeats_it(repository):
    first = repository.git('rev-parse', 'HEAD')
    fix = repository.commit({'tools/helper.py': 'def read(): return 1\n'})
    last = repository.commit({'platform-manifest.yaml': 'b: 2\n'})
    assert fault(repository, last, fix, []) is None and fault(repository, fix, fix, []) is None
    assert fault(repository, first, fix, [last]) and fault(repository, first, fix, [first, last]) is None
    repository.git('checkout', '-q', '-b', 'elsewhere', first)
    unmerged = repository.commit({'tools/helper.py': 'def read(): return 2\n'})
    repository.git('checkout', '-q', last)
    assert fault(repository, first, unmerged, []) is None


def test_the_code_of_a_gate_is_what_its_workflow_runs(repository):
    assert set(code_of(WORKFLOW, Tree(repository.root, 'HEAD'))) == {WORKFLOW, 'tools/check.py', 'tools/helper.py'}
    changed = repository.commit({WORKFLOW: 'run: true\n'})
    assert changed_code(repository.root, WORKFLOW, changed) == [WORKFLOW, 'tools/check.py', 'tools/helper.py']


RECORD = {'case': 'cite', 'failedRun': RUN, 'fixCommit': 'a' * 40}


@pytest.mark.parametrize('fixes', [
    [RECORD | {'reason': 'flaky'}], [RECORD | {'fixCommit': 'trunk'}], [RECORD | {'failedRun': 'run 1'}], [RECORD | {'case': ''}],
    [RECORD, RECORD], [RECORD, RECORD | {'fixCommit': 'b' * 40}], 'none'])
def test_a_record_that_says_more_or_less_is_refused(tmp_path, fixes):
    path = tmp_path / 'fixes.json'
    path.write_text(json.dumps({'schema': rig_fixes.SCHEMA, 'fixes': fixes}), encoding='utf-8')
    with pytest.raises(ValueError):
        rig_fixes.load(path)


def test_the_committed_records_are_readable():
    assert isinstance(rig_fixes.load().commits, dict)
