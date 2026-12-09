"""Release promise checks in validate: the Studio pin the Console serves, the v2 contract and rulings, and
producer liveness with an injectable run history."""
import datetime as dt

import pytest

import release_promise_checks as checks
import trunk_reachability as tr
import validate_platform as vp
from test_platform import StubCompareClient, _bound_sdk_fixture, _real_files


@pytest.mark.parametrize(("path", "value", "message"), [
    (("installer", "sha"), "trunk", "installer.sha must be a full"),
    (("installer", "package", "templateSha256"), "sha256:short", "installer.package.templateSha256"),
    (("installer", "package", "url"), "http://example.test/x/", "installer.package.url"),
    (("components", "honua-server", "releaseVersion"), None, "honua-server.releaseVersion"),
    (("components", "honua-console", "studio"), None, "honua-console.studio must pin"),
    (("components", "honua-console", "artifactSha256"), None, "honua-console must pin its static bundle"),
])
def test_candidate_binding_fields_are_required_and_exact(path, value, message):
    manifest, matrix = _real_files()
    parent = manifest
    for key in path[:-1]:
        parent = parent[key]
    if value is None:
        del parent[path[-1]]
    else:
        parent[path[-1]] = value
    assert any(message in error for error in vp.validate(manifest, matrix, None).errors)


def test_a_pending_installer_package_is_valid_but_binds_no_promise_identity():
    manifest, _, _ = _bound_sdk_fixture()
    manifest["installer"]["package"]["templateSha256"] = "pending"
    f = vp.Findings()
    vp.check_exact_candidate(manifest, f)
    assert not any("installer" in error for error in f.errors)


def test_exact_candidate_refuses_a_studio_pin_the_console_does_not_serve():
    manifest, _, _ = _bound_sdk_fixture()
    served = {**manifest["components"]["honua-console"]["studio"], "tag": "v0.0.1"}
    f = vp.Findings()
    checks.check_console_studio_lock(manifest, StubCompareClient(studio=served), f)
    assert any("differs from the Console's scripts/studio-release.lock.json" in error for error in f.errors)
    f = vp.Findings()
    checks.check_console_studio_lock(manifest, StubCompareClient(), f)
    assert f.ok, f.errors


NOW = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)


def _promise_findings(history):
    f = vp.Findings()
    checks.check_release_promise(f, history, NOW)
    return f.errors


def test_committed_release_promise_and_rulings_are_valid_offline():
    assert _promise_findings(None) == []


def test_a_row_naming_a_missing_workflow_fails_validate():
    def history(repo, workflow):
        if workflow == "gate-rc2-aot-soak.yml":
            raise FileNotFoundError(workflow)
        return NOW
    errors = _promise_findings(history)
    assert errors == ["release promise row aot-soak: honua-io/honua-release/gate-rc2-aot-soak.yml does not exist"]


def test_a_row_without_a_successful_run_in_thirty_days_fails_validate():
    stale = {"ci.yml": NOW - dt.timedelta(days=31), "cite-evidence-report.yml": None}
    errors = _promise_findings(lambda repo, workflow: stale.get(workflow, NOW))
    assert errors == [
        "release promise row full-ci: honua-io/honua-server/ci.yml has no successful trunk run in the last 30 days",
        "release promise row cite: honua-io/honua-server/cite-evidence-report.yml has no successful trunk run "
        "in the last 30 days",
    ]


def test_planned_rows_are_not_checked_for_liveness():
    seen = []
    _promise_findings(lambda repo, workflow: seen.append(workflow) or NOW)
    assert "candidate-round.yml" not in seen and "exploratory-receipt.yml" not in seen


def test_a_local_producer_missing_from_the_repository_fails_offline(monkeypatch):
    real = checks.promise.load_contract()
    real["rows"][8]["producer"]["workflows"] = ["no-such-gate.yml"]
    monkeypatch.setattr(checks.promise, "load_contract", lambda: real)
    assert _promise_findings(None) == [
        "release promise row aot-regression: honua-io/honua-release/no-such-gate.yml does not exist"]


def test_github_history_maps_a_missing_workflow_and_reads_the_newest_own_repository_success():
    class Client:
        def json(self, path):
            if "missing.yml" in path:
                raise tr.ReachabilityError("gh: Not Found (HTTP 404)")
            return {"workflow_runs": [
                {"created_at": "2026-12-09T08:00:00Z", "head_repository": {"full_name": "someone/honua-server"}},
                {"created_at": "2026-12-08T21:51:30Z", "head_repository": {"full_name": "honua-io/honua-server"}}]}
    last = checks.github_trunk_success(Client())
    assert last("honua-io/honua-server", "ci.yml") == dt.datetime(2026, 12, 8, 21, 51, 30, tzinfo=dt.timezone.utc)
    with pytest.raises(FileNotFoundError):
        last("honua-io/honua-server", "missing.yml")
