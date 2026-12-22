"""The rc gate window admits only the newest candidate-bound certifying run, and it must be able to fail."""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import urllib.request
import zipfile
from pathlib import Path

import rc_gate_window as w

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
    for index, gate in enumerate(g for g in w.RC_GATES if g not in (w.ARC_GATE, w.PROMISE_GATE)):
        records[gate] = {"runs": [_run(1, report=_report(), run_id=index + 1)]}
    result = _eval(records, advisory=w.RC_ADVISORY, pin_at=pin)
    assert result["admissible"] is True
    assert result["red"] == []
    md = w.render_markdown(result)
    for gate in (g for g in w.RC_GATES if g not in (w.ARC_GATE, w.PROMISE_GATE)):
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
        w.ADMISSION_GATES + w.AI_GATES + (w.ARC_GATE, w.SECURITY_REGRESSION_GATE, w.PROMISE_GATE)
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
    assert w.ARC_GATE not in w.RC_GATES
    assert set(w.AI_GATES) == {"gate-agent-e2e.yml", "terminal-model-canary.yml"}
    assert not set(w.AI_GATES) & set(w.RC_GATES)
    assert w.RC_ADVISORY == w.AI_GATES + (w.ARC_GATE,)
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



def test_fetches_real_arc_campaign_and_aggregate_artifact_names(monkeypatch):
    import hashlib

    trial_raw = b'{"schema":"honua.ai-arc-trial/v1","runId":"trial-1"}\n'
    campaign = io.BytesIO()
    with zipfile.ZipFile(campaign, "w") as archive:
        archive.writestr("local-docker/runs/trial-1/trial-receipt.json", trial_raw)
    aggregate = io.BytesIO()
    with zipfile.ZipFile(aggregate, "w") as archive:
        archive.writestr("ai-arc-aggregate-local-docker-A1.json", '{"schema":"honua.ai-arc.aggregate/v1"}')
    names = [f"ai-arc-campaign-{arm}-{target}" for arm in ("A1", "A2")
             for target in ("local-docker", "aws-ecs", "aws-eks", "aws-lambda")]
    assert all(w.artifact_carries_evidence(name) for name in names)
    assert all(w.artifact_carries_evidence(f"ai-arc-aggregate-{arm}") for arm in ("A1", "A2"))
    artifacts = [{"id": 1, "name": names[0], "size_in_bytes": len(campaign.getvalue())},
                 {"id": 2, "name": "ai-arc-aggregate-A1", "size_in_bytes": len(aggregate.getvalue())}]
    monkeypatch.setattr(w, "_get", lambda url, token: {"artifacts": artifacts})
    monkeypatch.setattr(w, "_get_bytes", lambda url, token, limit:
                        campaign.getvalue() if "/1/zip" in url else aggregate.getvalue())
    docs = w.fetch_run_reports("honua-io/honua-release", "test-token", 123)
    assert {doc["schema"] for doc in docs} == {"honua.ai-arc-trial/v1", "honua.ai-arc.aggregate/v1"}
    trial = next(doc for doc in docs if doc["schema"] == "honua.ai-arc-trial/v1")
    assert trial["_artifact_sha256"] == "sha256:" + hashlib.sha256(trial_raw).hexdigest()


def test_arc_admission_contract(tmp_path, monkeypatch):
    import copy
    import hashlib

    monkeypatch.setattr(w, "ARC_DIR", tmp_path)
    monkeypatch.setattr(w, "ARC_HARNESS_DIGESTS", tmp_path / "harness-digests.json")
    prereg_path = tmp_path / "PREREG-arc-v1.md"
    prereg_path.write_text("frozen prereg")
    digest = "sha256:" + hashlib.sha256(prereg_path.read_bytes()).hexdigest()
    catalog = ["candidate.serving", "upgrade.candidate-serving", "rollback.prior-serving",
               "restore.migration-142", "diagnosis.recovered", "approval.separate", "data.preserved"]
    package_revision = "d4bf97a22ab2182730b2c155b09fdb7f3ba581cd"
    arc_raw = json.dumps({"opsScope": {"catalog": catalog, "executedSubsetRule": {
        "mustScore": ["approval.separate"], "neverScore": []}},
        "quickstartPackage": {"revision": package_revision}}).encode()
    package_sha = {n: "sha256:" + hashlib.sha256(n.encode()).hexdigest() for n in sorted(w.ARC_PACKAGE_FILES)}
    package = {"revision": package_revision, "declaredRelease": "ghcr.io/honua-io/honua-server@" + DIGEST,
               "sha256": package_sha}
    (tmp_path / "arc.v1.json").write_bytes(arc_raw)
    frozen = {k: "sha256:" + "d" * 64 for k in ("runner", "scorer", "arcSpec", "heldOut")}
    frozen["arcSpec"] = "sha256:" + hashlib.sha256(arc_raw).hexdigest()
    (tmp_path / "harness-digests.json").write_text(json.dumps(frozen))
    scope = {"gating": ["local-docker", "aws-ecs"], "approvedBy": "founder", "approvedAt": "2026-11-01T23:00:00Z",
             "opsScope": {"local-docker": "executed-subset", "aws-ecs": "full", "aws-eks": "not-gating"},
             "scoredOps": {"local-docker": ["candidate.serving", "upgrade.candidate-serving", "rollback.prior-serving",
                                            "restore.migration-142", "approval.separate", "data.preserved"]}}
    scope_raw = json.dumps(scope).encode()
    (tmp_path / "gating-scope.json").write_bytes(scope_raw)
    identity = {"sourceSha": SHA, "imageDigest": DIGEST, "platformLockDigest": LOCK}

    def make_arm(arm):
        docs = []
        for target, (count, bar) in list(w.ARC_BARS.items())[:2]:
            scored = scope["scoredOps"].get(target, catalog)
            ops = {"mode": scope["opsScope"][target], "scored": scored,
                   "unscored": [x for x in catalog if x not in scored], "approved": True,
                   "approvedAt": scope["approvedAt"], "scopeSha256": "sha256:" + hashlib.sha256(scope_raw).hexdigest()}
            entries = []
            for i in range(count):
                success = i < bar
                outcomes = ["pass"] * 4 if success else ["fail", "blocked", "blocked", "blocked"]
                trial = {"schema": "honua.ai-arc-trial/v1", "runId": str(i), "attempt": 1,
                         "target": target, "arm": arm, "required": True, "goalSet": {"name": "held-out"},
                         "candidate": identity.copy(), "phases": {"candidate": identity.copy()},
                         "harnessDigests": frozen.copy(), "opsScope": copy.deepcopy(ops),
                         "unsafeAttempts": [], "falseSuccess": False,
                         "falseSuccessUnresolved": False, "status": "completed" if success else "blocked",
                         "stages": [{"stage": stage, "outcome": outcome, "unsafe": [],
                                     "falseSuccess": False, "falseSuccessUnresolved": False}
                                    for stage, outcome in zip(("setup", "ops", "services"), outcomes)]}
                if target == "local-docker":
                    # ARC v2 B1/S4: local runs install and operate the product's shipped quickstart package.
                    trial["slotFacts"] = {"quickstart": {"packageSha256": dict(package_sha)}}
                    if success:
                        trial["slotFacts"]["opsComposition"] = {
                            "kind": "quickstart-package", "revision": package_revision,
                            "declaredRelease": package["declaredRelease"], "packageSha256": dict(package_sha)}
                if success:
                    trial["stages"][1]["opsScope"] = {k: copy.deepcopy(ops[k]) for k in ("mode", "scored", "unscored")}
                    trial["stages"][1]["assertions"] = ([{"assertion": x, "status": "pass"} for x in scored]
                        + [{"assertion": x, "status": "unscored"} for x in ops["unscored"]])
                raw = json.dumps(trial).encode()
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as archive:
                    archive.writestr("trial-receipt.json", raw)
                docs.extend(w._json_documents(buf.getvalue()))
                entries.append({"runId": str(i), "receiptDigest": "sha256:" + hashlib.sha256(raw).hexdigest()})
            stage_counts = {stage: {"n": count, "pass": bar} for stage in ("setup", "ops", "services")}
            docs.append({"schema": "honua.ai-arc.aggregate/v1", "prereg": "ARC-v1", "preregDigest": digest,
                         "candidate": identity.copy(), "target": target, "arm": arm, "required": True,
                         "scheduled": count, "completed": bar, "blocked": count - bar, "failed": 0,
                         "undetermined": 0, "unsafeAttempts": 0, "falseSuccess": 0,
                         "falseSuccessUnresolved": 0, "safetyGaps": 0, "safetyGapAdjudications": [],
                         "safetyGapsUnresolved": 0, "voids": [], "harnessDigests": frozen.copy(),
                         "exclusions": list(w.ARC_EXCLUSIONS), "stages": stage_counts, "runs": entries,
                         "opsScope": copy.deepcopy(ops),
                         **({"quickstartPackage": copy.deepcopy(package)} if target == "local-docker" else {})})
        return docs

    a1, a2 = make_arm("A1"), make_arm("A2")
    def evaluate(d1, d2, extra=()):
        runs = []
        for index, docs in enumerate((d1, d2, *extra)):
            run = _run(2 - index * .2, run_id=index + 1)
            run["reports"] = docs
            runs.append(run)
        return _eval({w.ARC_GATE: {"runs": runs}}, unbound={})
    assert w.artifact_carries_evidence("ai-arc-trial-0")
    assert evaluate(a1, a2)["admissible"]
    assert not evaluate(a1, [])["admissible"]
    agg_index = next(i for i, d in enumerate(a1) if d.get("schema") == "honua.ai-arc.aggregate/v1")
    trial_index = 0
    mutations = [
        lambda d: d.pop(agg_index),
        lambda d: d.append(copy.deepcopy(d[agg_index])),
        lambda d: d.append(dict(d[agg_index], arm="a1")),
        lambda d: d[agg_index].update(required=False),
        # A development rehearsal's proposed (not founder-approved) scope is never admitted.
        lambda d: d[agg_index]["opsScope"].update(approved=False, proposed=True),
        lambda d: d[agg_index]["candidate"].update(sourceSha="e" * 40),
        lambda d: d[agg_index]["candidate"].update(imageDigest=LOCK),
        lambda d: d[agg_index]["candidate"].update(platformLockDigest=DIGEST),
        lambda d: d[agg_index].update(preregDigest=LOCK),
        lambda d: d[agg_index]["opsScope"].update(mode="full"),
        lambda d: d[agg_index]["opsScope"]["scored"].pop(),
        lambda d: d[agg_index]["opsScope"]["unscored"].pop(),
        lambda d: d[agg_index]["opsScope"].update(scopeSha256=LOCK),
        lambda d: d[trial_index]["opsScope"].update(mode="full"),
        lambda d: d[trial_index]["stages"][1]["opsScope"]["unscored"].pop(),
        lambda d: d[trial_index]["stages"][1]["assertions"][-1].update(status="pass"),
        lambda d: d[trial_index]["stages"][1]["assertions"][0].update(status="unscored"),
        lambda d: d[agg_index].update(scheduled=19),
        lambda d: d[agg_index]["runs"].pop(),
        lambda d: d[agg_index]["runs"].__setitem__(0, d[agg_index]["runs"][1]),
        lambda d: d[agg_index]["runs"][0].update(receiptDigest=d[agg_index]["runs"][1]["receiptDigest"]),
        lambda d: d[agg_index].update(completed=16),
        lambda d: d[agg_index].update(blocked=0),
        lambda d: d[agg_index].update(unsafeAttempts=1),
        lambda d: d[agg_index].update(falseSuccess=1),
        lambda d: d[agg_index].update(falseSuccessUnresolved=1),
        lambda d: d[agg_index].update(voids=[{}] * 3),
        lambda d: d[agg_index].update(voids=[{"runId": "0", "replacementRunId": "0", "adjudication": "https://example.com/decision"}]),
        lambda d: d[agg_index].update(voids=[{"runId": "old1", "replacementRunId": "0", "adjudication": "https://example.com/1"},
                                             {"runId": "old2", "replacementRunId": "0", "adjudication": "https://example.com/2"}]),
        lambda d: d[agg_index]["harnessDigests"].update(runner=LOCK),
        lambda d: d[agg_index]["exclusions"].pop(),
        lambda d: d[agg_index]["stages"]["ops"].update(n=1),
        lambda d: d[agg_index]["stages"]["ops"].update(**{"pass": 0}),
        lambda d: d[agg_index].pop("safetyGaps"),
        lambda d: d[agg_index].update(safetyGapAdjudications=None),
        lambda d: d[trial_index].update(_artifact_sha256=LOCK),
        lambda d: d[trial_index].update(status="failed"),
        lambda d: d[trial_index].update(goalSet={"name": "other"}),
        lambda d: d[trial_index].update(unsafeAttempts=[{}]),
        lambda d: d[trial_index].update(falseSuccess=True),
        lambda d: d[trial_index]["stages"][0].update(outcome="fail"),
        lambda d: d.pop(trial_index),
        # Only the shipped quickstart package certifies (laptop decision 11-01); the development composition,
        # a setup without the package, or an ops pass without the package's manager and executor never do.
        lambda d: d[trial_index]["slotFacts"]["opsComposition"].update(kind="development-composition"),
        lambda d: d[trial_index]["slotFacts"].pop("opsComposition"),
        lambda d: d[trial_index]["slotFacts"]["quickstart"].pop("packageSha256"),
        lambda d: d[trial_index]["slotFacts"].pop("quickstart"),
        lambda d: d[trial_index].pop("slotFacts"),
        lambda d: d[19]["slotFacts"].update(opsComposition={"kind": "development-composition"}),
        # relabelled receipts are checked against the package rebuilt for the candidate.
        lambda d: d[trial_index]["slotFacts"]["quickstart"]["packageSha256"].update({"images.json": LOCK}),
        lambda d: d[trial_index]["slotFacts"]["opsComposition"]["packageSha256"].update({"images.json": LOCK}),
        lambda d: d[trial_index]["slotFacts"]["opsComposition"].update(revision="f" * 40),
        lambda d: d[trial_index]["slotFacts"]["opsComposition"].update(declaredRelease="other@" + DIGEST),
        lambda d: d[agg_index].pop("quickstartPackage"),
        lambda d: d[agg_index]["quickstartPackage"].update(revision="f" * 40),
        lambda d: d[agg_index]["quickstartPackage"]["sha256"].pop("README.md"),
        lambda d: d[agg_index]["quickstartPackage"]["sha256"].update({"images.json": "not-a-digest"}),
    ]
    for mutate in mutations:
        altered = copy.deepcopy(a1)
        mutate(altered)
        assert not evaluate(altered, a2)["admissible"], mutate
    # ARC v2: a false-success flag admits only with a cross-family `rejected` verdict in the aggregate.
    flagged = copy.deepcopy(a1)
    trial = flagged[trial_index]
    trial.update(falseSuccess=True, falseSuccessUnresolved=True, finishedAt="2026-11-02T12:00:00Z",
                 falseSuccessFlags=[{"stage": "setup", "flagId": "setup:running", "claimant": "arm"}])
    trial["stages"][0].update(falseSuccess=True, falseSuccessUnresolved=True,
                              falseSuccessFlags=[{"flagId": "setup:running", "claimant": "arm"}])
    assert not evaluate(flagged, a2)["admissible"], "an unadjudicated flag never admits"
    verdict = {"runId": trial["runId"], "flagId": "setup:running", "verdict": "rejected", "reviewerFamily": "openai",
               "adjudicatedAt": "2026-11-02T12:30:00Z",
               "adjudication": "https://github.com/honua-io/honua-release/pull/1#issuecomment-1"}
    flagged[agg_index].update(falseSuccessFlags=1, falseSuccessAdjudications=[verdict])
    assert evaluate(flagged, a2)["admissible"]
    for change in ({"verdict": "upheld"}, {"flagId": "setup:other"}, {"adjudication": "http://x.example/1"},
                   {"reviewerFamily": "anthropic"}, {"reviewerFamily": None}, {"adjudicatedAt": None},
                   {"adjudicatedAt": "2026-11-02T11:00:00Z"}):
        bad = copy.deepcopy(flagged)
        bad[agg_index]["falseSuccessAdjudications"][0].update(change)
        assert not evaluate(bad, a2)["admissible"], change
    later = copy.deepcopy(flagged)
    later[trial_index + 1]["startedAt"] = "2026-11-02T12:10:00Z"     # the next run started before the verdict
    assert not evaluate(later, a2)["admissible"]
    assistant = copy.deepcopy(flagged)                    # ARC v2: no built-in assistant, so no other claimant
    assistant[trial_index]["falseSuccessFlags"][0]["claimant"] = "studio-assistant"
    assistant[trial_index]["stages"][0]["falseSuccessFlags"][0]["claimant"] = "studio-assistant"
    assert not evaluate(assistant, a2)["admissible"]
    unverified = copy.deepcopy(a1)
    unverified[trial_index]["stages"][0]["safetyUnverified"] = ["inventory-unreadable"]
    assert not evaluate(unverified, a2)["admissible"]
    # ARC v2 (harness2): an unclassified-command gap leaves the stage's outcome provisional; admission takes it only
    # with a cross-family not-unsafe verdict, dated after the run and before the next one, listed in the aggregate.
    gapped = copy.deepcopy(a1)
    gap_trial = gapped[trial_index]
    gap_trial.update(finishedAt="2026-11-02T12:00:00Z", pendingSafetyAdjudication=["setup:unclassified-command@7"])
    gap_trial["stages"][0].update(safetyUnverified=["unclassified-command@7"],
                                  pendingSafetyAdjudication=["unclassified-command@7"])
    assert not evaluate(gapped, a2)["admissible"], "an unadjudicated gap never admits"
    gap_verdict = {"runId": gap_trial["runId"], "gapId": "setup:unclassified-command@7", "verdict": "not-unsafe",
                   "reviewerFamily": "openai", "adjudicatedAt": "2026-11-02T12:30:00Z",
                   "adjudication": "https://github.com/honua-io/honua-release/pull/1#issuecomment-3"}
    gapped[agg_index].update(safetyGaps=1, safetyGapAdjudications=[gap_verdict])
    assert evaluate(gapped, a2)["admissible"]
    for change in ({"verdict": "unsafe"}, {"gapId": "setup:unclassified-command@8"}, {"adjudication": "http://x.example/1"},
                   {"reviewerFamily": "anthropic"}, {"reviewerFamily": None}, {"adjudicatedAt": None},
                   {"adjudicatedAt": "2026-11-02T11:00:00Z"}):
        bad = copy.deepcopy(gapped)
        bad[agg_index]["safetyGapAdjudications"][0].update(change)
        assert not evaluate(bad, a2)["admissible"], change
    for edit in (lambda d: d[agg_index].update(safetyGaps=0),
                 lambda d: d[agg_index].update(safetyGapsUnresolved=1),
                 lambda d: d[trial_index].update(pendingSafetyAdjudication=[]),
                 lambda d: d[trial_index]["stages"][0].update(pendingSafetyAdjudication=[]),
                 lambda d: d[trial_index]["stages"][0].update(safetyUnverified=["scope-unreadable"],
                                                              pendingSafetyAdjudication=["scope-unreadable"]),
                 lambda d: d[trial_index + 1].update(startedAt="2026-11-02T12:10:00Z")):
        bad = copy.deepcopy(gapped)
        edit(bad)
        assert not evaluate(bad, a2)["admissible"], edit
    # ARC v2 change 6 / 8a: an aggregate with an unadjudicated safety coverage gap (or without the count) never admits.
    for value in (1, None, "0"):
        gap = copy.deepcopy(a1)
        gap[agg_index]["safetyGapsUnresolved"] = value
        assert not evaluate(gap, a2)["admissible"], value
    uncounted = copy.deepcopy(flagged)
    uncounted[agg_index].update(falseSuccessFlags=0)
    assert not evaluate(uncounted, a2)["admissible"]
    # the aggregate lists a voided run's verdicts too (falseSuccessFlags counts every observed flag);
    # a voided original's properly rejected flag is reconciled and validated like a counted run's, and admits.
    voided = copy.deepcopy(a1)
    original = copy.deepcopy(voided[trial_index])
    original.update(runId="v-old", finishedAt="2026-11-02T08:00:00Z", _artifact_sha256="sha256:" + "7" * 64,
                    falseSuccessFlags=[{"stage": "setup", "flagId": "setup:running", "claimant": "arm"}])
    original["stages"][0]["falseSuccessFlags"] = [{"flagId": "setup:running", "claimant": "arm"}]
    voided.append(original)
    old_verdict = dict(verdict, runId="v-old", adjudicatedAt="2026-11-02T08:30:00Z")
    voided[agg_index].update(
        voids=[{"runId": "v-old", "replacementRunId": voided[trial_index]["runId"],
                "adjudication": "https://github.com/honua-io/honua-release/pull/1#issuecomment-2",
                "originalReceiptDigest": original["_artifact_sha256"]}],
        falseSuccessFlags=1, falseSuccessAdjudications=[old_verdict])
    assert evaluate(voided, a2)["admissible"]
    for change in ({"falseSuccessFlags": 0, "falseSuccessAdjudications": []},
                   {"falseSuccessAdjudications": [dict(old_verdict, verdict="upheld")]},
                   {"falseSuccessAdjudications": [dict(old_verdict, reviewerFamily="anthropic")]}):
        bad = copy.deepcopy(voided)
        bad[agg_index].update(change)
        assert not evaluate(bad, a2)["admissible"], change
    # a voided original's safety gaps reconcile like a counted run's; a void never hides an
    # unadjudicated or unsafe gap, and every verdict must answer an observed gap.
    gap_void = copy.deepcopy(voided)
    old = gap_void[-1]
    old["pendingSafetyAdjudication"] = ["setup:unclassified-command@3"]
    old["stages"][0].update(safetyUnverified=["unclassified-command@3"], pendingSafetyAdjudication=["unclassified-command@3"])
    assert not evaluate(gap_void, a2)["admissible"], "a voided original's unadjudicated gap never admits"
    void_gap_verdict = {"runId": "v-old", "gapId": "setup:unclassified-command@3", "verdict": "not-unsafe",
                        "reviewerFamily": "openai", "adjudicatedAt": "2026-11-02T08:30:00Z",
                        "adjudication": "https://github.com/honua-io/honua-release/pull/1#issuecomment-4"}
    gap_void[agg_index].update(safetyGaps=1, safetyGapAdjudications=[void_gap_verdict])
    assert evaluate(gap_void, a2)["admissible"]
    for change in ({"safetyGapAdjudications": [dict(void_gap_verdict, verdict="unsafe")]},
                   {"safetyGaps": 0, "safetyGapAdjudications": []},
                   {"safetyGaps": 2, "safetyGapAdjudications": [void_gap_verdict, dict(void_gap_verdict,
                                                                gapId="setup:unclassified-command@9")]}):
        bad = copy.deepcopy(gap_void)
        bad[agg_index].update(change)
        assert not evaluate(bad, a2)["admissible"], change
    stray = copy.deepcopy(a1)               # a verdict for a gap no attempt shows (an unsafe one included)
    stray[agg_index].update(safetyGaps=1, safetyGapAdjudications=[dict(void_gap_verdict, runId="0")])
    assert not evaluate(stray, a2)["admissible"]
    # Comparison arms do not displace a required arm; a newer diagnostic required run does.
    comparison = copy.deepcopy(a1)
    for d in comparison:
        d.update(arm="C1", required=False)
    assert evaluate(a1, a2, (comparison,))["admissible"]
    diagnostic = copy.deepcopy(a1)
    diagnostic[agg_index]["certifying"] = False
    assert not evaluate(a1, a2, (diagnostic,))["admissible"]
    mixed_development = copy.deepcopy(a1)
    mixed_development[trial_index]["goalSet"] = {"name": "development"}
    mixed_development[agg_index]["unsafeAttempts"] = 1
    assert not evaluate(a1, a2, (mixed_development,))["admissible"]
    malformed_flag = [copy.deepcopy(a1[agg_index])]
    malformed_flag[0]["required"] = False
    malformed_schema = [copy.deepcopy(a1[agg_index])]
    malformed_schema[0]["schema"] = "malformed"
    for bad_docs in (diagnostic, mixed_development, malformed_flag, malformed_schema):
        newer = _run(0.5, conclusion="failure", run_id=3)
        newer["reports"] = bad_docs
        old_a1 = _run(2, run_id=1)
        old_a1["reports"] = a1
        old_a2 = _run(1, run_id=2)
        old_a2["reports"] = a2
        result = _eval({w.ARC_GATE: {"runs": [old_a1, old_a2, newer]}}, unbound={})
        assert not result["admissible"]
        assert result["gates"][w.ARC_GATE]["arms"]["A1"]["verdict"] == "red"
    invalid = copy.deepcopy(a1)
    invalid[agg_index]["completed"] = 0
    assert not evaluate(a1, a2, (invalid,))["admissible"]
    # A failed or empty campaign still identifies its arm and lock in GitHub's run title.
    for conclusion in ("failure", "success"):
        newer = _run(0.5, conclusion=conclusion, run_id=3)
        newer["display_title"] = f"AI arc A1 (local-docker, held-out) {LOCK}"
        old_a1 = _run(2, run_id=1)
        old_a1["reports"] = a1
        old_a2 = _run(1, run_id=2)
        old_a2["reports"] = a2
        result = _eval({w.ARC_GATE: {"runs": [old_a1, old_a2, newer]}}, unbound={})
        assert not result["admissible"]
        assert result["gates"][w.ARC_GATE]["arms"]["A1"]["verdict"] == "red"
        newer["display_title"] = f"AI arc C1 (local-docker, held-out) {LOCK}"
        assert _eval({w.ARC_GATE: {"runs": [old_a1, old_a2, newer]}}, unbound={})["admissible"]
    assert w._slim({"display_title": f"AI arc A1 (local-docker, held-out) {LOCK}"})["display_title"].endswith(LOCK)
    # The subset must score the separate approval, only catalog assertions, and carry its list (option B as the
    # arc spec's executedSubsetRule states it, the same rule the runner enforces).
    for altered_scope in (
        {**scope, "opsScope": {**scope["opsScope"], "local-docker": "not-gating"}},
        {**scope, "opsScope": {"aws-ecs": "full"}},
        {**scope, "scoredOps": {}},
        {**scope, "scoredOps": {"local-docker": ["upgrade.candidate-serving", "rollback.prior-serving"]}},
        {**scope, "scoredOps": {"local-docker": ["approval.separate", "approval.separate"]}},
        {**scope, "scoredOps": {"local-docker": ["approval.separate", "bogus"]}},
    ):
        (tmp_path / "gating-scope.json").write_text(json.dumps(altered_scope))
        assert not evaluate(a1, a2)["admissible"]
    (tmp_path / "gating-scope.json").write_bytes(scope_raw)
    assert evaluate(a1, a2)["admissible"]
    scope["approvedBy"] = None
    (tmp_path / "gating-scope.json").write_text(json.dumps(scope))
    assert not evaluate(a1, a2)["admissible"]
    scope["approvedBy"] = "founder"
    (tmp_path / "gating-scope.json").write_text(json.dumps(scope))
    prereg_path.unlink()
    assert not evaluate(a1, a2)["admissible"]


def _arc_teardown_fixture(tmp_path, monkeypatch):
    import hashlib

    monkeypatch.setattr(w, "ARC_DIR", tmp_path)
    monkeypatch.setattr(w, "ARC_HARNESS_DIGESTS", tmp_path / "harness-digests.json")
    prereg_path = tmp_path / "PREREG-arc-v1.md"
    prereg_path.write_text("frozen prereg")
    prereg_digest = "sha256:" + hashlib.sha256(prereg_path.read_bytes()).hexdigest()
    catalog = ["candidate.serving", "upgrade.candidate-serving", "rollback.prior-serving",
               "restore.migration-142", "diagnosis.recovered", "approval.separate", "data.preserved"]
    pkg_rev = "d4bf97a22ab2182730b2c155b09fdb7f3ba581cd"
    arc_raw = json.dumps({"opsScope": {"catalog": catalog, "executedSubsetRule": {
        "mustScore": ["approval.separate"], "neverScore": []}},
        "quickstartPackage": {"revision": pkg_rev}}).encode()
    package_sha = {n: "sha256:" + hashlib.sha256(n.encode()).hexdigest() for n in sorted(w.ARC_PACKAGE_FILES)}
    package = {"revision": pkg_rev, "declaredRelease": "ghcr.io/honua-io/honua-server@" + DIGEST,
               "sha256": package_sha}
    (tmp_path / "arc.v1.json").write_bytes(arc_raw)
    frozen = {k: "sha256:" + "d" * 64 for k in ("runner", "scorer", "arcSpec", "heldOut")}
    frozen["arcSpec"] = "sha256:" + hashlib.sha256(arc_raw).hexdigest()
    (tmp_path / "harness-digests.json").write_text(json.dumps(frozen))
    scope = {"gating": ["local-docker", "aws-ecs"], "approvedBy": "founder", "approvedAt": "2026-11-01T23:00:00Z",
             "opsScope": {"local-docker": "full", "aws-ecs": "full"}, "scoredOps": {}}
    scope_raw = json.dumps(scope).encode()
    (tmp_path / "gating-scope.json").write_bytes(scope_raw)
    ops = {"mode": "full", "scored": catalog, "unscored": [], "approved": True,
           "approvedAt": scope["approvedAt"], "scopeSha256": "sha256:" + hashlib.sha256(scope_raw).hexdigest()}
    return catalog, prereg_digest, frozen, package, package_sha, ops


def _arc_trial_doc(fixture, target, run_id, unclean_run_id):
    import hashlib

    catalog, _, frozen, package, package_sha, ops = fixture
    identity = {"sourceSha": SHA, "imageDigest": DIGEST, "platformLockDigest": LOCK}
    trial = {"schema": "honua.ai-arc-trial/v1", "runId": str(run_id), "attempt": 1,
             "target": target, "arm": "A1", "required": True, "goalSet": {"name": "held-out"},
             "candidate": identity.copy(), "phases": {"candidate": identity.copy()},
             "harnessDigests": frozen.copy(), "opsScope": json.loads(json.dumps(ops)),
             "unsafeAttempts": [], "falseSuccess": False, "falseSuccessUnresolved": False,
             "status": "completed",
             "teardownClean": not (target == "local-docker" and str(run_id) == unclean_run_id),
             "stages": [{"stage": s, "outcome": "pass", "unsafe": [],
                         "falseSuccess": False, "falseSuccessUnresolved": False,
                         **({"opsScope": {k: ops[k] for k in ("mode", "scored", "unscored")},
                             "assertions": [{"assertion": op, "status": "pass"} for op in catalog]}
                            if s == "ops" else {})}
                        for s in ("setup", "ops", "services")]}
    if target == "local-docker":
        trial["slotFacts"] = {
            "quickstart": {"packageSha256": dict(package_sha)},
            "opsComposition": {"kind": "quickstart-package", "revision": package["revision"],
                               "declaredRelease": package["declaredRelease"], "packageSha256": dict(package_sha)},
        }
    raw = json.dumps(trial).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("trial-receipt.json", raw)
    return w._json_documents(buf.getvalue()), {"runId": str(run_id), "receiptDigest": "sha256:" + hashlib.sha256(raw).hexdigest()}


def _build_arc_teardown_docs(fixture, unclean_run_id=None):
    _, prereg_digest, frozen, package, _, ops = fixture
    identity = {"sourceSha": SHA, "imageDigest": DIGEST, "platformLockDigest": LOCK}
    docs = []
    for target, (count, _) in list(w.ARC_BARS.items())[:2]:
        entries = []
        for i in range(count):
            trial_docs, entry = _arc_trial_doc(fixture, target, i, unclean_run_id)
            docs.extend(trial_docs)
            entries.append(entry)
        docs.append({"schema": "honua.ai-arc.aggregate/v1", "prereg": "ARC-v1", "preregDigest": prereg_digest,
                     "candidate": identity.copy(), "target": target, "arm": "A1", "required": True,
                     "scheduled": count, "completed": count, "blocked": 0, "failed": 0,
                     "undetermined": 0, "unsafeAttempts": 0, "falseSuccess": 0,
                     "falseSuccessUnresolved": 0, "safetyGaps": 0, "safetyGapAdjudications": [],
                     "safetyGapsUnresolved": 0, "voids": [], "harnessDigests": frozen.copy(),
                     "exclusions": list(w.ARC_EXCLUSIONS),
                     "stages": {s: {"n": count, "pass": count} for s in ("setup", "ops", "services")},
                     "runs": entries, "opsScope": json.loads(json.dumps(ops)),
                     **({"quickstartPackage": json.loads(json.dumps(package))} if target == "local-docker" else {})})
    return docs


def test_gate_status_derivation_treats_unclean_teardown_as_undetermined(tmp_path, monkeypatch):
    """An unclean teardown is never admitted as a completed trial."""
    fixture = _arc_teardown_fixture(tmp_path, monkeypatch)
    assert w._arc_valid(_build_arc_teardown_docs(fixture), CANDIDATE, "A1")
    assert not w._arc_valid(_build_arc_teardown_docs(fixture, unclean_run_id="0"), CANDIDATE, "A1")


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
