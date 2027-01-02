"""GitHub API retries: transient answers are retried, refusals are not."""
import pytest

import github_api


def _gh_result(returncode, stdout='', stderr=''):
    class Result:
        pass
    result = Result()
    result.returncode, result.stdout, result.stderr = returncode, stdout, stderr
    return result


@pytest.mark.parametrize('stderr', [
    'gh: Bad Gateway (HTTP 502)',
    'gh: Too Many Requests (HTTP 429)',
    'gh: API rate limit exceeded for installation ID 1. (HTTP 403)',
    'gh: You have triggered an abuse detection mechanism (HTTP 403)',
])
def test_github_api_retries_transient_http_and_rate_limit_then_succeeds(monkeypatch, stderr):
    answers = iter([_gh_result(1, stderr=stderr), _gh_result(0, stdout='{"ok": true}')])
    sleeps = []
    monkeypatch.setattr(github_api.subprocess, 'run', lambda *args, **kwargs: next(answers))
    monkeypatch.setattr(github_api.time, 'sleep', sleeps.append)
    assert github_api.gh('api', 'repos/honua-io/honua-release/pulls/1') == {'ok': True}
    assert len(sleeps) == 1


@pytest.mark.parametrize('stderr', [
    'gh: Resource not accessible by integration (HTTP 403)',
    'gh: TLS verification failed for request (HTTP 403)',
    'gh: Request timeout waiting for upstream policy (HTTP 403)',
])
def test_github_api_fails_immediately_on_non_rate_limit_403(monkeypatch, stderr):
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return _gh_result(1, stderr=stderr)

    monkeypatch.setattr(github_api.subprocess, 'run', run)
    monkeypatch.setattr(github_api.time, 'sleep', lambda _: pytest.fail('non-rate-limit 403 must not retry'))
    with pytest.raises(ValueError, match=r'HTTP 403.*repos/honua-io/honua-release/pulls/1'):
        github_api.gh('api', 'repos/honua-io/honua-release/pulls/1')
    assert len(calls) == 1


def test_github_api_budget_exhaustion_reports_last_status_and_path(monkeypatch):
    sleeps = []
    monkeypatch.setattr(github_api.subprocess, 'run',
                        lambda *args, **kwargs: _gh_result(1, stderr='gh: Bad Gateway (HTTP 502)'))
    monkeypatch.setattr(github_api.time, 'sleep', sleeps.append)
    with pytest.raises(ValueError, match=r'HTTP 502.*300-second.*repos/honua-io/honua-release/pulls/7'):
        github_api.gh('api', 'repos/honua-io/honua-release/pulls/7')
    assert sum(sleeps) == 300
