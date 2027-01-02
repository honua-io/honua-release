"""A finding that the security scan was told to ignore keeps the supply row from counting."""
from __future__ import annotations

import subprocess

import pytest

import accepted_exceptions as accepted
from candidate_lock_file import ReleaseRepository
import release_promise_v2 as promise

CANDIDATE = promise.Candidate('sha256:' + 'a' * 64, {'serverDigest': 'sha256:' + 'b' * 64}, 'c' * 40)
COMMENT = 'ignore:AVD-1'
COMMITS = {
    'none': {}, 'empty': {'.trivyignore.yaml': 'misconfigurations: []'},
    'two listed': {'.trivyignore.yaml': 'misconfigurations:\n  - {id: A}\nvulnerabilities:\n  - {id: B}'},
    'plain list': {'.trivyignore': '# why\n\nCVE-1\nCVE-2 exp:2027-01-01\nCVE-3\n'},
    'comments': {'main.tf': f'#trivy:{COMMENT}\n', 'modules/a.tf': f'x = 1 # tfsec:{COMMENT}\n'},
    'all three': {'.trivyignore.yaml': 'misconfigurations:\n  - {id: A}', '.trivyignore': 'CVE-1', 'main.tf': f'#trivy:{COMMENT}\n'},
    'broken': {'.trivyignore.yaml': '['}, 'a list': {'.trivyignore.yaml': '- A'},
    'current': {'.trivyignore.yaml': 'misconfigurations:\n  - {id: A}'},
}


@pytest.fixture(scope='module')
def repository(tmp_path_factory):
    root = tmp_path_factory.mktemp('repository')

    def git(*command: str) -> str:
        return subprocess.run(['git', '-C', str(root), '-c', 'user.name=t', '-c', 'user.email=t@example.test', *command],
                              check=True, capture_output=True, text=True).stdout.strip()
    git('init', '-q')
    commits = {}
    for name, files in COMMITS.items():
        git('rm', '-rq', '--ignore-unmatch', '.')
        for path, content in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(content, encoding='utf-8')
        git('add', '-A')
        git('commit', '-q', '--allow-empty', '-m', name)
        commits[name] = git('rev-parse', 'HEAD')
    return ReleaseRepository(root), commits


@pytest.fixture
def limits(repository, monkeypatch):
    read, commits = repository
    monkeypatch.setattr(accepted, 'ReleaseRepository', lambda: read)

    def found(*names: str, title: str = CANDIDATE.id) -> tuple:
        runs = [{'head_sha': commits.get(name, 'd' * 40), 'display_title': f'gate {title}'} for name in names]
        return accepted.blocking_limits({accepted.WORKFLOW: {'runs': runs}}, CANDIDATE)
    return found


def test_a_scan_without_exceptions_is_not_limited(limits):
    assert limits('none') == limits('empty') == limits('none', 'empty') == ()


@pytest.mark.parametrize(('commit', 'used'), [('two listed', 2), ('plain list', 3), ('comments', 2), ('all three', 3)])
def test_the_limit_counts_every_kind_of_exception_at_the_commit_the_scan_ran_at(limits, commit, used):
    assert f'exceptions in use: {used}.' in limits(commit)[0] and f'exceptions in use: {used}.' in limits('none', commit)[0]


def test_before_any_scan_names_the_candidate_the_current_exceptions_count(limits):
    assert 'in use: 1.' in limits()[0] and 'in use: 1.' in limits('none', title='another candidate')[0]


@pytest.mark.parametrize('commit', ['broken', 'a list', 'a commit nobody has'])
def test_a_commit_nobody_can_read_limits_too(limits, commit):
    assert 'nobody could read' in limits('none', commit)[0]


def test_files_nobody_can_search_limit_too(limits, monkeypatch):
    monkeypatch.setattr(accepted, 'INLINE', '(')
    assert 'nobody could read' in limits('none')[0]
