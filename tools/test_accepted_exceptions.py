"""A finding that the security scan was told to ignore keeps the supply row from counting."""
from __future__ import annotations

import subprocess

import pytest

import accepted_exceptions as accepted
import release_promise_v2 as promise

CANDIDATE = promise.Candidate('sha256:' + 'a' * 64, {'serverDigest': 'sha256:' + 'b' * 64}, 'c' * 40)
LEDGERS = {'none': None, 'empty': 'misconfigurations: []', 'two': 'misconfigurations:\n  - {id: A}\nvulnerabilities:\n  - {id: B}',
           'broken': '[', 'a list': '- A', 'HEAD': 'misconfigurations:\n  - {id: A}'}


class Repository:
    def git(self, *command: str) -> bytes:
        if command[2] not in LEDGERS:
            raise subprocess.CalledProcessError(128, command)
        return b'' if LEDGERS[command[2]] is None else accepted.LEDGER.encode()

    def file(self, commit: str, path: str) -> bytes:
        return LEDGERS[commit].encode()


@pytest.fixture(autouse=True)
def repository(monkeypatch):
    monkeypatch.setattr(accepted, 'ReleaseRepository', Repository)


def limits(*commits: str, title: str = CANDIDATE.id) -> tuple:
    runs = [{'head_sha': commit, 'display_title': f'gate {title}'} for commit in commits]
    return accepted.blocking_limits({accepted.WORKFLOW: {'runs': runs}}, CANDIDATE)


def test_a_scan_without_exceptions_is_not_limited():
    assert limits('none') == limits('empty') == limits('none', 'empty') == ()


def test_the_limit_counts_every_exception_at_the_commit_the_scan_ran_at():
    assert 'exceptions in use: 2.' in limits('two')[0] and 'exceptions in use: 2.' in limits('none', 'two')[0]


def test_before_any_scan_names_the_candidate_the_current_ledger_counts():
    assert 'in use: 1.' in limits()[0] and 'in use: 1.' in limits('none', title='another candidate')[0]
    assert 'in use: 1.' in accepted.blocking_limits({}, CANDIDATE)[0]


@pytest.mark.parametrize('commit', ['broken', 'a list', 'a commit nobody has'])
def test_a_ledger_nobody_can_read_limits_too(commit):
    assert 'nobody could read' in limits('none', commit)[0]
