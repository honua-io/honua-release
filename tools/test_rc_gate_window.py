"""The rc gate window admits only the newest candidate-bound certifying run, and it must be able to fail."""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import urllib.request
import zipfile
from pathlib import Path

import pytest

import rc_gate_window as w
import release_promise_v2 as promise

NOW = dt.datetime(2026, 10, 22, 12, 0, tzinfo=dt.timezone.utc)
SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
LOCK = "sha256:" + "c" * 64
CANDIDATE = w.Candidate(SHA, DIGEST, LOCK)


def _report(*, sha=SHA, digest=DIGEST, lock=LOCK, status="pass", certifying=True, scope=None):
    doc = {
        "status": status,
        "certifying": certifying,
        "certifyingScope": certifying,
        "serverSha": sha,
        "imageDigest": digest,
        "platformLockDigest": lock,
    }
    if scope is not None:
        doc["requestedScope"] = scope
    return doc


def _run(days_ago: float, conclusion: str = "success", report: dict | None = None,
         sha: str = "abc123def456", run_id: int = 1):
    started = NOW - dt.timedelta(days=days_ago)
    at = started.strftime("%Y-%m-%dT%H:%M:%SZ")
    finished = (started + dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": run_id, "html_url": f"https://x/run/{run_id}", "created_at": at,
            "run_started_at": at, "updated_at": finished, "run_attempt": 1,
            "conclusion": conclusion, "status": "completed", "event": "schedule",
            "head_sha": sha, "report": report}


def _eval(records, advisory=(), unbound=None, pin_at=None):
    kwargs = {"candidate": CANDIDATE, "advisory": advisory, "pin_at": pin_at}
    if unbound is not None:
        kwargs["unbound"] = unbound
    return w.evaluate(records, NOW, 7, **kwargs)


def test_cloud_parity_and_security_regression_are_candidate_bound_fail_closed():
    for gate in (w.LAUNCH_STACK_GATE, w.RUNS_ITSELF_GATE, w.SECURITY_REGRESSION_GATE):
        assert gate in w.CANDIDATE_BOUND_GATES
        assert gate in w.RC_GATES
        assert _eval({gate: {"runs": []}}, unbound={})["admissible"] is False
        assert _eval({gate: {"runs": [_run(1, report=_report(), run_id=1)]}}, unbound={})["admissible"] is True
        assert _eval({gate: {"runs": [_run(1, "failure", report=_report(status="fail"), run_id=2)]}}, unbound={})["admissible"] is False


def test_exact_candidate_match_is_admissible():
    records = {"gate-upgrade.yml": {"runs": [_run(1, report=_report(), run_id=7)]}}
    result = _eval(records, unbound={})
    assert result["admissible"] is True
    gate = result["gates"]["gate-upgrade.yml"]
    assert gate["verdict"] == "green"
    assert gate["candidate_bound"] is True
    assert gate["last_green_build"] == SHA[:12]
    assert result["candidate"]["server_digest"] == DIGEST
    assert result["candidate"]["platform_lock"] == LOCK


def test_a_different_candidate_does_not_admit():
    others = (
        _report(sha="d" * 40),
        _report(digest="sha256:" + "e" * 64),
        _report(lock="sha256:" + "f" * 64),
        None,
    )
    for report in others:
        result = _eval({"gate-upgrade.yml": {"runs": [_run(0.5, report=report)]}}, unbound={})
        assert result["admissible"] is False, report
        assert "no completed run binds" in result["gates"]["gate-upgrade.yml"]["reason"]
    mixed = _eval({"gate-upgrade.yml": {"runs": [
        _run(2, report=_report(sha="d" * 40), run_id=1),
        _run(0.4, report=_report(), run_id=2),
    ]}}, unbound={})
    assert mixed["admissible"] is True


def test_older_green_plus_newer_red_for_the_same_candidate_refuses():
    records = {"gate-upgrade.yml": {"runs": [
        _run(2, "success", _report(certifying=True), run_id=1),
        _run(0.2, "failure", _report(status="fail", certifying=False), run_id=2),
    ]}}
    result = _eval(records, unbound={})
    assert result["admissible"] is False
    assert result["red"] == ["gate-upgrade.yml"]
    assert "supersedes an older green" in result["gates"]["gate-upgrade.yml"]["reason"]
    assert "conclusion failure" in result["gates"]["gate-upgrade.yml"]["reason"]


def test_a_newer_failure_of_another_candidate_does_not_supersede():
    records = {"gate-upgrade.yml": {"runs": [
        _run(1, "success", _report(), run_id=1),
        _run(0.1, "failure", _report(sha="d" * 40, status="fail", certifying=False), run_id=2),
    ]}}
    assert _eval(records, unbound={})["admissible"] is True


def test_diagnostic_run_does_not_count_and_supersedes_an_older_green():
    records = {"gate-upgrade.yml": {"runs": [
        _run(2, "success", _report(certifying=True), run_id=1),
        _run(0.2, "success", _report(certifying=False), run_id=2),
    ]}}
    result = _eval(records, unbound={})
    gate = result["gates"]["gate-upgrade.yml"]
    assert result["admissible"] is False
    assert gate["verdict"] == "red"
    assert "diagnostic or focused run" in gate["reason"]
    assert "supersedes an older green" in gate["reason"]

    alone = _eval({"gate-upgrade.yml": {"runs": [_run(0.2, "success", _report(certifying=False))]}}, unbound={})
    assert alone["admissible"] is False
    assert "diagnostic or focused run" in alone["gates"]["gate-upgrade.yml"]["reason"]


def test_a_diagnostic_run_that_does_not_name_the_candidate_does_not_count():
    diagnostic = {"status": "pass", "certifying": False, "certifyingScope": False,
                  "requestedScope": {"target": "aws-eks"}}
    hidden = _eval({"gate-upgrade.yml": {"runs": [
        _run(1, "success", _report(), run_id=1),
        _run(0.1, "success", diagnostic, run_id=2),
    ]}}, unbound={})
    assert hidden["admissible"] is True
    alone = _eval({"gate-upgrade.yml": {"runs": [_run(0.1, "success", diagnostic)]}}, unbound={})
    assert alone["admissible"] is False


def test_partial_target_does_not_count_even_when_the_workflow_succeeded():
    report = _report(certifying=True, scope={"target": "aws-ecs"})
    result = _eval({"gate-upgrade.yml": {"runs": [_run(0.2, "success", report)]}}, unbound={})
    assert result["admissible"] is False
    assert "diagnostic or focused run" in result["gates"]["gate-upgrade.yml"]["reason"]


def test_canary_and_upgrade_receipt_shapes_match_the_candidate():
    canary = {"status": "pass", "lockDigest": LOCK,
              "serverImage": {"digest": DIGEST, "sourceSha": SHA}}
    upgrade = {"overallStatus": "pass", "runtimeIdentity": {
        "imageDigest": DIGEST, "sourceRevision": SHA, "platformLockDigest": LOCK}}
    for name, report in (("terminal-model-canary.yml", canary), ("gate-upgrade.yml", upgrade)):
        result = _eval({name: {"runs": [_run(0.4, "success", report)]}}, unbound={})
        assert result["admissible"] is True, name


def _phase(sha: str, digest: str, lock: str) -> dict:
    return {"runtimeIdentity": {"imageDigest": digest, "sourceRevision": sha, "platformLockDigest": lock}}


def test_upgrade_receipt_matches_only_the_candidate_phase():
    """A→B→A must certify B. The prior install and the rollback must not certify A, and a SHA, digest,
    and lock taken from different phases must not assemble a candidate."""
    prior_sha, prior_digest, prior_lock = "d" * 40, "sha256:" + "e" * 64, "sha256:" + "f" * 64
    receipt = {
        "overallStatus": "pass",
        "priorLockDigest": prior_lock,
        "candidateLockDigest": LOCK,
        "phases": {
            "install": _phase(prior_sha, prior_digest, prior_lock),
            "candidate": _phase(SHA, DIGEST, LOCK),
            "rollback": _phase(prior_sha, prior_digest, prior_lock),
        },
    }
    assert w.matches_candidate(receipt, CANDIDATE)
    assert not w.matches_candidate(receipt, w.Candidate(prior_sha, prior_digest, prior_lock))
    assert not w.matches_candidate(receipt, w.Candidate(prior_sha, DIGEST, prior_lock))
    admitted = _eval({"gate-upgrade.yml": {"runs": [_run(0.3, "success", receipt)]}}, unbound={})
    assert admitted["admissible"] is True


def test_a_failed_upgrade_of_another_candidate_does_not_supersede():
    prior = _phase(SHA, DIGEST, LOCK)
    other_sha, other_digest, other_lock = "d" * 40, "sha256:" + "e" * 64, "sha256:" + "f" * 64
    failed = {
        "status": "fail",
        "priorLockDigest": LOCK,
        "candidateLockDigest": other_lock,
        "phases": {
            "install": prior,
            "candidate": _phase(other_sha, other_digest, other_lock),
            "rollback": prior,
        },
    }
    result = _eval({"gate-upgrade.yml": {"runs": [
        _run(2, "success", _report(), run_id=1),
        _run(0.2, "failure", failed, run_id=2),
    ]}}, unbound={})
    assert result["admissible"] is True
    assert result["gates"]["gate-upgrade.yml"]["verdict"] == "green"


def test_local_canary_artifact_name_is_evidence():
    assert w.artifact_carries_evidence("terminal-model-canary-local-docker-1")
    assert w.artifact_carries_evidence("terminal-model-canary-harness-receipt")
    assert w.artifact_carries_evidence("cloud-gate-report")
    assert w.artifact_carries_evidence("upgrade-kind-evidence-normal-pair")
    assert not w.artifact_carries_evidence("candidate-server-log")


def test_unbound_older_green_plus_newer_red_blocks():
    pin = NOW - dt.timedelta(days=5)
    records = {"manifest-validate.yml": {"runs": [
        _run(0.2, "failure", run_id=2),
        _run(2, "success", run_id=1),
    ]}}
    result = _eval(records, pin_at=pin)
    gate = result["gates"]["manifest-validate.yml"]
    assert result["admissible"] is False
    assert gate["verdict"] == "red"
    assert gate["reason"] != w.MANIFEST_PIN_PASS
    assert "supersedes an older green" in gate["reason"]
    assert "conclusion failure" in gate["reason"]


def test_unbound_run_before_the_pin_commit_does_not_count():
    pin = NOW - dt.timedelta(days=1)
    before = _eval({"manifest-validate.yml": {"runs": [_run(2, "success", run_id=1)]}}, pin_at=pin)
    assert before["admissible"] is False
    assert "before the manifest pin" in before["gates"]["manifest-validate.yml"]["reason"]
    # A run that starts at the pin commit's timestamp has not started after it.
    same = _eval({"manifest-validate.yml": {"runs": [_run(1, "success", run_id=3)]}}, pin_at=pin)
    assert same["admissible"] is False
    assert "before the manifest pin" in same["gates"]["manifest-validate.yml"]["reason"]


def test_unbound_latest_green_after_the_pin_is_manifest_pin_bound():
    pin = NOW - dt.timedelta(days=3)
    result = _eval({"manifest-validate.yml": {"runs": [_run(1, "success", run_id=4)]}}, pin_at=pin)
    gate = result["gates"]["manifest-validate.yml"]
    assert result["admissible"] is True
    assert gate["verdict"] == "green"
    assert gate["candidate_bound"] is False
    assert gate["binding"] == "manifest-pin"
    assert gate["reason"] == w.MANIFEST_PIN_PASS
    assert gate["last_green_build"] == "manifest-pin"
    assert result["manifest_pin_bound"] == ["manifest-validate.yml"]
    md = w.render_markdown(result)
    assert f"| `manifest-validate.yml` | ✅ {w.MANIFEST_PIN_PASS} |" in md
    assert w.UNBOUND_GATE_LIMITATIONS["manifest-validate.yml"] in md


def test_unbound_diagnostic_or_stale_or_missing_run_does_not_pass():
    pin = NOW - dt.timedelta(days=3)
    diagnostic = {"certifying": False, "requestedScope": {"target": "aws-eks"}}
    focused = _eval({"manifest-validate.yml": {"runs": [
        _run(2, "success", run_id=1),
        _run(0.2, "success", diagnostic, run_id=2),
    ]}}, pin_at=pin)
    assert focused["admissible"] is False
    assert "diagnostic, focused, or partial" in focused["gates"]["manifest-validate.yml"]["reason"]
    assert "supersedes an older green" in focused["gates"]["manifest-validate.yml"]["reason"]
    # No report at all is not diagnostic. The workflow did not expose a focused scope.
    stale = _eval({"manifest-validate.yml": {"runs": [_run(7.01, "success")]}},
                  pin_at=NOW - dt.timedelta(days=10))
    assert "outside the 7-day window" in stale["gates"]["manifest-validate.yml"]["reason"]
    missing = _eval({"manifest-validate.yml": {"runs": []}}, pin_at=pin)
    assert "no completed trunk run" in missing["gates"]["manifest-validate.yml"]["reason"]
    unpinned = _eval({"manifest-validate.yml": {"runs": [_run(1, "success")]}})
    assert unpinned["admissible"] is False
    assert "pin commit was not found" in unpinned["gates"]["manifest-validate.yml"]["reason"]


def test_other_required_gates_pass_when_bound_match_and_unbound_are_manifest_pin_green():
    pin = NOW - dt.timedelta(days=3)
    records = {}
    for index, gate in enumerate(g for g in w.RC_GATES if g != w.PROMISE_GATE):
        records[gate] = {"runs": [_run(1, report=_report(), run_id=index + 1)]}
    result = _eval(records, advisory=w.RC_ADVISORY, pin_at=pin)
    assert result["admissible"] is True
    assert result["red"] == []
    md = w.render_markdown(result)
    for gate in (g for g in w.RC_GATES if g != w.PROMISE_GATE):
        row = result["gates"][gate]
        assert row["verdict"] == "green"
        if gate in w.CANDIDATE_BOUND_GATES:
            assert row["reason"] != w.MANIFEST_PIN_PASS
            assert row.get("binding") != "manifest-pin"
        else:
            assert row["reason"] == w.MANIFEST_PIN_PASS
            assert row["binding"] == "manifest-pin"
            assert f"| `{gate}` | ✅ {w.MANIFEST_PIN_PASS} |" in md


def test_never_run_and_stale_bound_gates_block():
    never = _eval({"gate-upgrade.yml": {"runs": []}}, unbound={})
    assert never["red"] == ["gate-upgrade.yml"]
    assert "no completed run binds" in never["gates"]["gate-upgrade.yml"]["reason"]
    stale = _eval({"gate-upgrade.yml": {"runs": [_run(7.01, report=_report())]}}, unbound={})
    assert stale["red"] == ["gate-upgrade.yml"]
    assert "outside the 7-day window" in stale["gates"]["gate-upgrade.yml"]["reason"]


def test_a_red_advisory_gate_does_not_block_when_the_required_gate_qualifies():
    records = {
        "gate-upgrade.yml": {"runs": [_run(1, report=_report(), run_id=1)]},
        "terminal-model-canary.yml": {"runs": []},
    }
    result = _eval(records, advisory=("terminal-model-canary.yml",), unbound={})
    assert result["admissible"] is True
    assert result["red"] == []
    assert result["advisory_red"] == ["terminal-model-canary.yml"]
    assert "⚠️" in w.render_markdown(result)


def test_gate_partition_covers_every_train_and_ai_gate_once():
    covered = set(w.CANDIDATE_BOUND_GATES) | set(w.UNBOUND_GATE_LIMITATIONS)
    assert covered == set(
        w.ADMISSION_GATES + w.AI_GATES + (w.SECURITY_REGRESSION_GATE, w.PROMISE_GATE)
    )
    assert not (set(w.CANDIDATE_BOUND_GATES) & set(w.UNBOUND_GATE_LIMITATIONS))
    assert all(text.strip() for text in w.UNBOUND_GATE_LIMITATIONS.values())


def test_gate_list_matches_release_train_uses():
    """Every reusable workflow release-train.yml calls, local or pinned, is in TRAIN_GATES, and nothing extra."""
    called = set(re.findall(r"^\s+uses:\s*\S*\.github/workflows/([\w.-]+\.yml)", w.RELEASE_TRAIN.read_text(), re.M))
    assert called == set(w.TRAIN_GATES), (called ^ set(w.TRAIN_GATES))
    assert "gate-protocol-certification.yml" in w.TRAIN_GATES


def test_ga_deferred_gates_are_real_gates_and_excluded_from_rc_set():
    assert set(w.GA_DEFERRED) <= set(w.TRAIN_GATES + w.AI_GATES)
    assert not set(w.GA_DEFERRED) & set(w.RC_GATES)
    assert "gate-build-test.yml" in w.RC_GATES


def test_rc_set_reports_ai_gates_including_arc_as_advisory():
    """AI journeys remain reported as Preview evidence and advisory for RC admission."""
    assert len(w.RC_GATES) == 20
    assert set(w.AI_GATES) == {"gate-agent-e2e.yml", "terminal-model-canary.yml"}
    assert not set(w.AI_GATES) & set(w.RC_GATES)
    assert w.RC_ADVISORY == w.AI_GATES
    assert set(w.GA_DEFERRED) == {"capacity-soak.yml", "rollback-certification.yml", "gate-upgrade.yml"}


def test_gate_upgrade_is_ga_deferred_but_still_a_train_gate_and_candidate_bound():
    """Founder decision 2026-11-02: reported, never required, for rc; still a GA gate with its receipt binding."""
    assert "gate-upgrade.yml" in w.GA_DEFERRED and "gate-upgrade.yml" not in w.RC_GATES
    assert "gate-upgrade.yml" in w.TRAIN_GATES and "gate-upgrade.yml" in w.CANDIDATE_BOUND_GATES


def test_rc_release_evaluates_the_verified_lock_and_enforces_before_publish():
    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/rc-release.yml").read_text()
    invocation = re.search(r"python tools/rc_gate_window\.py.*?--enforce", workflow, re.DOTALL)
    assert invocation is not None
    body = invocation.group()
    assert "--platform-lock-file candidate-lock/platform-lock.json" in body
    assert workflow.index("uses: ./.github/actions/candidate-lock") < workflow.index("python tools/rc_gate_window.py")
    assert "needs: gate-window" in workflow
    assert "needs.gate-window.outputs.admissible == 'true'" in workflow
    assert "platform_lock:" in workflow and "lock_run_id:" in workflow
    bind = workflow.index("Bind the server image and commit to the admitted lock")
    assert workflow.index("python tools/rc_gate_window.py") < bind < workflow.index("ai_compliance_gate.py")
    assert '"$digest" != "$locked_digest"' in workflow and '"$SERVER_SHA" != "$locked_sha"' in workflow


def test_markdown_names_deferred_gates_and_the_candidate():
    result = _eval({"gate-upgrade.yml": {"runs": [_run(1, report=_report())]}}, unbound={})
    result["deferred_to_ga"] = ["gate-upgrade.yml"]
    md = w.render_markdown(result)
    assert "Deferred to GA" in md and "gate-upgrade.yml" in md
    assert SHA in md and DIGEST in md and LOCK in md


def test_artifact_redirect_drops_the_github_token_on_a_different_host():
    handler = w._NoCrossHostAuth()
    req = urllib.request.Request(
        "https://api.github.com/repos/honua-io/honua-release/actions/artifacts/1/zip",
        headers=w._headers("local-test-token"),
    )
    blob = handler.redirect_request(req, None, 302, "Found", {}, "https://blob.example/artifact.zip")
    assert blob.get_header("Authorization") is None
    same = handler.redirect_request(req, None, 302, "Found", {}, "https://api.github.com/repos/honua-io/honua-release/x")
    assert same.get_header("Authorization") == "Bearer local-test-token"


def test_artifact_zip_yields_report_objects_and_ignores_other_members():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("gate-report.json", json.dumps(_report()))
        archive.writestr("notes.txt", "not json")
        archive.writestr("broken.json", "{")
    docs = w._json_documents(buffer.getvalue())
    assert len(docs) == 1
    assert w.matches_candidate(docs[0], CANDIDATE)
    assert w._json_documents(b"not a zip") == []



def test_protocol_wrapper_is_ga_required_without_changing_rc_policy():
    assert w.PROTOCOL_GATE in w.ADMISSION_GATES
    assert w.PROTOCOL_GATE in w.CANDIDATE_BOUND_GATES
    assert w.PROTOCOL_GATE not in w.GA_DEFERRED
    assert w.PROTOCOL_GATE not in w.RC_GATES
    assert 'gate-protocol-certification.yml' not in w.ADMISSION_GATES
    assert _eval({w.PROTOCOL_GATE: {'runs': [_run(1, report=_report())]}})['admissible']
    newer = _run(0, conclusion='failure', run_id=2)
    newer['display_title'] = 'Protocol certification ' + CANDIDATE.platform_lock
    assert not _eval({w.PROTOCOL_GATE: {'runs': [_run(1, report=_report(), run_id=1), newer]}})['admissible']


def test_a_producer_run_that_is_running_again_outranks_an_older_pass(monkeypatch):
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    row = next(row for row in promise.load_contract()["rows"] if row["id"] == "cite")
    candidate = promise.Candidate(LOCK, {"serverDigest": DIGEST}, SHA)

    def stamp(hours):
        return (now - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def listed(run_id, started, ended, status, conclusion):
        return {"id": run_id, "created_at": stamp(started), "run_started_at": stamp(started), "updated_at": stamp(ended),
                "status": status, "conclusion": conclusion, "event": "workflow_dispatch", "head_branch": "trunk",
                "head_repository": {"full_name": "honua-io/honua-server"}, "path": ".github/workflows/cite-evidence-report.yml",
                "display_title": f"CITE {LOCK}"}

    passed = listed(1, 6, 4, "completed", "success")
    history = [passed]

    def github(url, token):
        wanted = "completed" if "status=completed" in url else None
        found = [run for run in history if wanted in (None, run["status"])]
        return {"workflow_runs": found, "total_count": len(found)}

    receipt = {"schema": promise.RECEIPT_SCHEMA, "row": "cite", "candidateId": LOCK, "executed": True,
               "checks": {"total": 3, "failed": 0}, "status": "pass", "observedAt": stamp(5),
               "observed": {"serverDigest": DIGEST}}
    monkeypatch.setattr(w, "_get", github)
    monkeypatch.setattr(w, "_promise_receipt", lambda source, run_id, token: receipt if run_id == 1 else None)
    admission = promise.Admission(candidate, now, dt.timedelta(days=7))
    source = w.ReceiptSource("honua-io/honua-server", "cite-evidence-report.yml", "cite.json")

    def status():
        runs = w._producer_runs(source, "token", admission)
        return promise.evaluate_row(row, {"cite-evidence-report.yml": runs}, admission)["status"]

    assert status() == "PASS"
    history.append(listed(3, 1, 0, "queued", None) | {"display_title": "CITE for another candidate"})
    assert status() == "PASS"
    history.append(listed(2, 1, 0, "in_progress", None))
    assert status() == "FAIL"


@pytest.mark.parametrize(("changes", "steps", "receipts", "status"), [
    ({}, [], {2}, "PASS"), ({}, [{"name": "Run the suite"}], {2}, "FAIL"), ({}, [], {1, 2}, "FAIL"),
    ({}, [{"name": "Use the immutable candidate inputs", "conclusion": "failure"}], {1, 2}, "NEVER BEGAN"),
    ({"run_attempt": 2}, [], {2}, "FAIL"), ({"run_attempt": 2, "conclusion": "success"}, [], {1, 2}, "FAIL")],
    ids=["no step ran", "a step ran", "it left a receipt", "its inputs were refused", "re-run in place", "re-run in place until it passed"])
@pytest.mark.parametrize("days", [1, 9], ids=["in the window", "before the window"])
def test_a_failed_run_of_the_candidate_is_read_with_what_github_recorded_of_it(monkeypatch, changes, steps, receipts, status, days):
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    row = next(row for row in promise.load_contract()["rows"] if row["id"] == "aot-soak")
    [workflow] = row["producer"]["workflows"]

    def run(run_id, day, **changes):
        ended = (now - dt.timedelta(days=day)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"id": run_id, "created_at": ended, "run_started_at": ended, "updated_at": ended, "status": "completed",
                "conclusion": "success", "event": "workflow_dispatch", "head_branch": "trunk", "run_attempt": 1,
                "head_repository": {"full_name": "honua-io/honua-release"}, "path": f".github/workflows/{workflow}",
                "display_title": f"AOT soak {LOCK}", "html_url": f"https://github.com/run/{run_id}"} | changes

    failed, passed = run(1, days, **{"conclusion": "failure"} | changes), run(2, 0.1)
    receipt = {"schema": promise.RECEIPT_SCHEMA, "row": "aot-soak", "candidateId": LOCK, "executed": True,
               "checks": {"total": 3, "failed": 0}, "status": "pass",
               "observed": {"serverDigest": DIGEST}}
    ended = {1: failed["updated_at"], 2: passed["updated_at"]}
    jobs = [{"name": "verify", "conclusion": "failure", "steps": steps}]

    def github(url, token):
        if "/attempts/" in url:
            return {"conclusion": "failure"}
        return {"jobs": jobs, "total_count": 1} if "/jobs?" in url else {"workflow_runs": [passed, failed], "total_count": 2}

    monkeypatch.setattr(w, "_get", github)
    monkeypatch.setattr(w, "_promise_receipt", lambda source, run_id, token:
                        receipt | {"observedAt": ended[run_id]} if run_id in receipts else None)
    admission = promise.Admission(promise.Candidate(LOCK, {"serverDigest": DIGEST}, SHA), now, dt.timedelta(days=7))
    result = promise.evaluate_row(row, w._row_runs(row, "token", admission), admission)
    assert result["status"] == ("PASS" if status == "NEVER BEGAN" else status)
    assert [run["run"] for run in result["neverBegan"]] == (["https://github.com/run/1"] if status == "NEVER BEGAN" else [])
    assert [retry["failedRun"] for retry in result.get("retries", [])] == (["https://github.com/run/1"] if status == "PASS" else [])


def _frozen_lock(digest):
    return json.dumps({"components": {"honua-server": {"artifacts": [{"kind": "image", "digest": digest}]}}}).encode()


@pytest.mark.parametrize(("observed", "frozen", "expected"), [
    (DIGEST, None, DIGEST), (None, DIGEST, DIGEST), (None, "sha256:" + "9" * 64, "sha256:" + "9" * 64), (None, None, None)],
    ids=["it observed the image", "its lock has the image", "its lock has another image", "its lock is gone"])
def test_the_image_of_another_candidates_run_is_read_from_its_receipt_or_its_lock(monkeypatch, observed, frozen, expected):
    lock = _frozen_lock(frozen)
    monkeypatch.setattr(w, "_completed_history", lambda listing, token, since: ([{"id": 1}], True))
    monkeypatch.setattr(w, "_artifact_file", lambda source, run_id, token: lock if frozen else None)
    w._locked_images.cache_clear()
    run = {"display_title": f"AOT soak {promise.candidate_id(lock)}",
           "receipt": {"observed": {"serverDigest": observed}} if observed else None}
    assert w._server_digest(run, "token", promise.Candidate(LOCK, {"serverDigest": DIGEST}, SHA)) == expected
    w._locked_images.cache_clear()


@pytest.mark.parametrize(("image", "status"), [(DIGEST, "FAIL"), ("sha256:" + "9" * 64, "PASS")])
def test_an_old_failure_of_another_candidate_is_read_with_its_server_image(monkeypatch, image, status):
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    row = next(row for row in promise.load_contract()["rows"] if row["id"] == "aot-soak")
    [workflow] = row["producer"]["workflows"]

    def run(run_id, day, candidate, conclusion):
        ended = (now - dt.timedelta(days=day)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"id": run_id, "created_at": ended, "run_started_at": ended, "updated_at": ended, "status": "completed",
                "conclusion": conclusion, "event": "workflow_dispatch", "head_branch": "trunk", "run_attempt": 1,
                "head_repository": {"full_name": "honua-io/honua-release"}, "path": f".github/workflows/{workflow}",
                "display_title": f"AOT soak {candidate}", "html_url": f"https://github.com/run/{run_id}"}

    passed, failed = run(2, 0.1, LOCK, "success"), run(1, 20, "sha256:" + "e" * 64, "failure")
    receipts = {
        1: {"status": "fail", "observed": {"serverDigest": image}},
        2: {"schema": promise.RECEIPT_SCHEMA, "row": "aot-soak", "candidateId": LOCK, "executed": True, "status": "pass",
            "checks": {"total": 3, "failed": 0}, "observedAt": passed["updated_at"], "observed": {"serverDigest": DIGEST}}}
    jobs = {"jobs": [{"name": "verify", "conclusion": "failure", "steps": [{"name": "Run the suite"}]}], "total_count": 1}
    monkeypatch.setattr(w, "_get", lambda url, token: jobs if "/jobs?" in url
                        else {"workflow_runs": [passed, failed], "total_count": 2})
    monkeypatch.setattr(w, "_promise_receipt", lambda source, run_id, token: receipts[run_id])
    admission = promise.Admission(promise.Candidate(LOCK, {"serverDigest": DIGEST}, SHA), now, dt.timedelta(days=7))
    assert promise.evaluate_row(row, w._row_runs(row, "token", admission), admission)["status"] == status


COMMIT_LISTING = f"/actions/workflows/ci.yml/runs?head_sha={SHA}"


def _commit_history(monkeypatch, runs, attempts):
    """Serve the commit's runs, and each earlier attempt by (run ID, attempt); refuse any other listing."""
    def github(url, token):
        if "/attempts/" in url:
            run_id, _, attempt = url.split("/runs/")[1].split("/")
            return {"conclusion": attempts[int(run_id), int(attempt)]}
        assert COMMIT_LISTING in url
        return {"workflow_runs": runs, "total_count": len(runs)}
    monkeypatch.setattr(w, "_get", github)
    return w.commit_runs(w.ReceiptSource("honua-io/honua-server", "ci.yml", "full-ci.json", commit=SHA), "token")


def test_commit_runs_are_asked_for_by_commit_and_keep_what_a_rerun_replaced(monkeypatch):
    rerun = {"id": 7, "run_attempt": 3, "created_at": "2020-01-01T00:00:00Z", "conclusion": "success"}
    [run] = _commit_history(monkeypatch, [rerun], {(7, 1): "failure", (7, 2): "cancelled"})
    assert run["earlier_conclusions"] == ["failure", "cancelled"] and run["conclusion"] == "success"


def test_a_commit_listing_that_is_short_of_its_total_is_unknown(monkeypatch):
    monkeypatch.setattr(w, "_get", lambda url, token: {"workflow_runs": [], "total_count": 1})
    assert w.commit_runs(w.ReceiptSource("honua-io/honua-server", "ci.yml", "", commit=SHA), "token") is None


def test_the_full_ci_row_reads_only_its_candidates_commit(monkeypatch):
    listings = []
    monkeypatch.setattr(w, "_get", lambda url, token: listings.append(url) or {"workflow_runs": [], "total_count": 0})
    admission = promise.Admission(promise.Candidate(LOCK, {}, SHA), NOW, dt.timedelta(days=7))
    records = w.fetch_promise_records(promise.load_contract(), "token", admission)
    assert records["full-ci"] == {"ci.yml": []}
    assert [COMMIT_LISTING in url for url in listings if "/ci.yml/" in url] == [True]


class _Broken:
    """Fails with each error in turn, then answers."""

    def __init__(self, *errors):
        self.errors = list(errors)

    def open(self, request, timeout):
        if self.errors:
            raise self.errors.pop(0)
        return io.BytesIO(b'{"ok": true}')


def _http_error(code):
    return w.urllib.error.HTTPError("https://api.github.com/x", code, "refused", {}, None)


def test_a_broken_read_is_asked_again_but_a_refusal_or_a_lasting_failure_is_not_an_answer(monkeypatch):
    monkeypatch.setattr(w.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(w, "_OPENER", _Broken(_http_error(502), w.http.client.IncompleteRead(b"")))
    assert w._get("https://api.github.com/x", "token") == {"ok": True}
    for errors in ([_http_error(403)], [_http_error(404)], [_http_error(502)] * w._READ_ATTEMPTS):
        monkeypatch.setattr(w, "_OPENER", _Broken(*errors))
        with pytest.raises(w.urllib.error.HTTPError):
            w._get("https://api.github.com/x", "token")


def test_get_bytes_retries_transient_errors_and_fails_fast_on_4xx(monkeypatch):
    sleeps = []
    monkeypatch.setattr(w.time, "sleep", sleeps.append)
    monkeypatch.setattr(w, "_OPENER", _Broken(_http_error(502), TimeoutError("timed out"),
                                              w.http.client.IncompleteRead(b"")))
    assert w._get_bytes("https://api.github.com/x", "token", 100) == b'{"ok": true}'
    assert len(sleeps) == 3
    for code in (403, 404):
        sleeps.clear()
        monkeypatch.setattr(w, "_OPENER", _Broken(_http_error(code)))
        with pytest.raises(w.urllib.error.HTTPError):
            w._get_bytes("https://api.github.com/x", "token", 100)
        assert sleeps == []
    sleeps.clear()
    monkeypatch.setattr(w, "_OPENER", _Broken(*([_http_error(503)] * w._READ_ATTEMPTS)))
    with pytest.raises(w.urllib.error.HTTPError):
        w._get_bytes("https://api.github.com/x", "token", 100)
    assert len(sleeps) == w._READ_ATTEMPTS - 1


@pytest.mark.parametrize(("gate", "failed"), [("cancelled", []), ("failure", ["CI Gate"])],
                         ids=["superseded", "a shard timed out"])
def test_a_cancelled_affected_run_tells_a_timeout_from_a_replacement(monkeypatch, gate, failed):
    run = {"id": 9, "run_attempt": 1, "created_at": "2026-12-10T00:00:00Z", "conclusion": "cancelled",
           "display_title": "CI affected x"}
    jobs = [{"name": "Test Suite Summary", "conclusion": "failure"}, {"name": "CI Gate", "conclusion": gate},
            {"name": "Server Tests (B)", "conclusion": "cancelled"}, {"name": "Server Tests (C)", "conclusion": "success"}]
    monkeypatch.setattr(w, "_get", lambda url, token: {"jobs": jobs, "total_count": len(jobs)} if "/jobs?" in url
                        else {"workflow_runs": [run], "total_count": 1})
    [read] = w.commit_runs(w.ReceiptSource("honua-io/honua-server", "ci.yml", "", commit=SHA), "token")
    assert read["failed_jobs"] == failed
