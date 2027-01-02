"""Release promise v2 admits a candidate only from executed, candidate-bound receipts."""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json

import pytest

import rc_gate_window as gate
import release_promise_v2 as promise
from emit_live_promise_receipts import OPERATES_IDS

NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=dt.timezone.utc)
SERVER_DIGEST = "sha256:" + "1" * 64
BUNDLE_SHA = "sha256:" + "2" * 64
TEMPLATE_SHA = "sha256:" + "3" * 64
QUALIFICATION_TEMPLATE_SHA = "sha256:" + "6" * 64
INSTALLER_SHA = "4" * 40
CONSOLE_SHA = "8" * 40
LOCK = {
    "components": {
        "honua-server": {"source": {"revision": "5" * 40},
                         "artifacts": [{"kind": "image", "digest": SERVER_DIGEST}]},
        "honua-console": {"source": {"revision": CONSOLE_SHA},
                          "artifacts": [{"kind": "static-bundle", "sha256": BUNDLE_SHA}]},
        "geospatial-grpc": {"source": {"revision": "7" * 40}},
        "honua-sdk-js": {"artifacts": [{"kind": "npm", "coordinate": "@honua/sdk-js", "version": "1.2.3"}]},
    },
    "installer": {"revision": INSTALLER_SHA,
                  "package": {"url": "https://example.invalid/candidates/x/", "manifestSha256": TEMPLATE_SHA,
                              "templateSha256": TEMPLATE_SHA},
                  "qualificationPackage": {"url": "https://example.invalid/candidates/x-qual/",
                                           "manifestSha256": QUALIFICATION_TEMPLATE_SHA,
                                           "templateSha256": QUALIFICATION_TEMPLATE_SHA}},
}
LOCK_BYTES = json.dumps(LOCK, sort_keys=True).encode()
CANDIDATE = promise.Candidate.from_lock(LOCK_BYTES)
ADMISSION = promise.Admission(CANDIDATE, NOW, dt.timedelta(days=7), blocking_limits=())
CONTRACT = promise.load_contract()
ROWS = {row["id"]: row for row in CONTRACT["rows"]}
OBSERVED = {"serverDigest": SERVER_DIGEST, "installerSha": INSTALLER_SHA, "templateSha256": TEMPLATE_SHA,
            "qualificationTemplateSha256": QUALIFICATION_TEMPLATE_SHA,
            "consoleBundleSha256": BUNDLE_SHA, "sdkVersions": {"@honua/sdk-js": "1.2.3"}}


def receipt(row_id: str, **changes) -> dict:
    doc = {"schema": promise.RECEIPT_SCHEMA, "row": row_id, "candidateId": CANDIDATE.id, "executed": True,
           "checks": {"total": 12, "failed": 0}, "status": "pass", "observedAt": "2026-12-10T10:30:00Z",
           "observed": {name: OBSERVED[name] for name in ROWS[row_id]["observes"]}}
    if row_id == promise.SECURITY_SUMMARY_ROW:
        doc["openHighFindings"] = 0
    doc.update(changes)
    return {key: value for key, value in doc.items() if value is not None}


def run(row_id: str, workflow: str, run_id: int = 1, **changes) -> dict:
    found = {"id": run_id, "status": "completed", "conclusion": "success", "head_branch": "trunk",
             "event": "workflow_dispatch", "path": f".github/workflows/{workflow}",
             "run_started_at": "2026-12-10T10:00:00Z", "updated_at": "2026-12-10T11:00:00Z",
             "html_url": f"https://github.com/honua-io/x/actions/runs/{run_id}",
             "display_title": f"{row_id} {CANDIDATE.id}", "receipt": receipt(row_id),
             "head_repository": {"full_name": ROWS[row_id]["producer"].get("repo")}}
    found.update(changes)
    return found


def built_row(row_id: str) -> dict:
    row = copy.deepcopy(ROWS[row_id])
    row["producer"]["state"] = "built"
    return row


def history(row_id: str, runs: list[dict]) -> dict | list:
    """The runs in the form their row is read in: every other row knows of gaps, a commit-bound one lists its commit."""
    return runs if row_id in promise.COMMIT_BOUND_ROWS else {"runs": runs, "gaps": []}


def verdict(row_id: str, runs: list[dict] | None = None, **receipt_changes) -> dict:
    row = built_row(row_id)
    workflow = row["producer"]["workflows"][0]
    runs = runs if runs is not None else [run(row_id, workflow, receipt=receipt(row_id, **receipt_changes))]
    return promise.evaluate_row(row, {workflow: history(row_id, runs)}, ADMISSION)


def test_committed_contract_has_the_fifteen_founder_rows():
    assert tuple(ROWS) == promise.ROW_IDS and len(ROWS) == 15
    removed = {"tenant-isolation-parity", "postgis-upgrade-recovery", "security-whitehat", "chaos",
               "operates-8-upgrade", "ai-operate", "ai-publish", "ai-build", "ai-migrate", "ai-injection"}
    assert not removed & set(ROWS)
    assert "ten fault rows" in ROWS["runs-itself"]["criterion"]
    assert len(OPERATES_IDS) == 10


def test_a_complete_receipt_passes():
    assert verdict("install")["status"] == "PASS"


def test_a_stub_receipt_without_executed_fails():
    result = verdict("install", executed=None)
    assert result["status"] == "FAIL" and "executed: true" in result["reason"]


@pytest.mark.parametrize("checks", [{"total": 0, "failed": 0}, {"total": 3, "failed": 1}, None,
                                    {"total": True, "failed": 0}])
def test_zero_failed_or_missing_checks_fail(checks):
    assert verdict("install", checks=checks)["status"] == "FAIL"


def test_a_receipt_for_another_candidate_fails():
    other = "sha256:" + "f" * 64
    assert promise.receipt_problem(receipt("install", candidateId=other), ROWS["install"], CANDIDATE) == \
        "receipt names another candidate"
    stale = run("install", "candidate-round.yml", receipt=receipt("install", candidateId=other),
                display_title=f"install {other}")
    assert verdict("install", [stale])["reason"] == "candidate-round.yml: no run names this candidate"


def test_an_observed_identity_that_differs_from_the_lock_fails():
    observed = {**receipt("install")["observed"], "serverDigest": "sha256:" + "9" * 64}
    result = verdict("install", observed=observed)
    assert result["status"] == "FAIL" and "observed serverDigest differs from the lock" in result["reason"]


def test_a_receipt_that_omits_a_required_identity_fails():
    observed = {key: value for key, value in receipt("install")["observed"].items() if key != "consoleBundleSha256"}
    assert "does not observe consoleBundleSha256" in verdict("install", observed=observed)["reason"]


def test_a_lock_without_the_installer_package_fails_every_install_row():
    lock = copy.deepcopy(LOCK)
    lock["installer"]["package"]["templateSha256"] = "pending"
    candidate = promise.Candidate.from_lock(json.dumps(lock).encode())
    problem = promise.receipt_problem(receipt("install", candidateId=candidate.id), ROWS["install"], candidate)
    assert problem == "the lock binds no templateSha256"


def test_a_newer_failed_run_for_the_candidate_supersedes_an_older_pass():
    workflow = "candidate-round.yml"
    older = run("install", workflow, 1, run_started_at="2026-12-09T10:00:00Z", updated_at="2026-12-09T11:00:00Z")
    newer = run("install", workflow, 2, conclusion="failure", receipt=None)
    assert verdict("install", [older, newer])["reason"].endswith(": run conclusion failure")


def test_a_run_that_names_no_candidate_counts_for_nothing_and_is_listed():
    named = soak(1, 9)
    unnamed = soak(2, 10, conclusion="failure", display_title="AOT soak dev-local", receipt=None,
                   triggering_actor={"login": "someone"})
    result = verdict("aot-soak", [named, unnamed])
    assert result["status"] == "PASS" and result["notCounted"] == [
        {"run": unnamed["html_url"], "actor": "someone", "reason": "it names no candidate"}]
    proving = soak(2, 10, display_title="AOT soak dev-local")
    assert verdict("aot-soak", [proving])["reason"] == "gate-rc2-aot-soak.yml: no run names this candidate"


def test_routine_runs_without_a_candidate_do_not_supersede_a_pass():
    workflow = "candidate-round.yml"
    older = run("install", workflow, 1, run_started_at="2026-12-09T10:00:00Z", updated_at="2026-12-10T11:30:00Z")
    scheduled = run("install", workflow, 2, conclusion="failure", receipt=None, display_title="weekly",
                    event="schedule")
    green = run("install", workflow, 3, receipt=None, display_title="manual scan")
    assert verdict("install", [older, scheduled, green])["status"] == "PASS"


def test_a_newer_run_for_another_candidate_does_not_supersede():
    workflow = "candidate-round.yml"
    older = run("install", workflow, 1, run_started_at="2026-12-09T10:00:00Z", updated_at="2026-12-10T11:30:00Z")
    other = run("install", workflow, 2, conclusion="failure", receipt=None,
                display_title="install sha256:" + "f" * 64, server="other")
    assert verdict("install", [older, other])["status"] == "PASS"


def test_a_green_run_without_a_receipt_fails():
    green = run("install", "candidate-round.yml", receipt=None)
    assert verdict("install", [green])["reason"].endswith(": receipt observedAt is not inside its run")


FAULT = "GitHub ran no step of any job and failed verify"
OTHER = "sha256:" + "e" * 64
FAILED_CHECKS = receipt("aot-soak", status="fail", checks={"total": 12, "failed": 3}, observedAt="2026-12-09T10:30:00Z")


def soak(run_id: int, day: int, **changes) -> dict:
    times = {"run_started_at": f"2026-12-{day:02}T10:00:00Z", "updated_at": f"2026-12-{day:02}T11:00:00Z",
             "receipt": receipt("aot-soak", observedAt=f"2026-12-{day:02}T10:30:00Z")}
    return run("aot-soak", "gate-rc2-aot-soak.yml", run_id, **times | changes)


def attempt(run_id: int, **changes) -> dict:
    return {"run": f"https://github.com/run/{run_id}", "actor": "someone", "conclusion": "failure", "neverBegan": None,
            "fault": None} | changes


def lost_soak(run_id: int, day: int, **changes) -> dict:
    return soak(run_id, day, **{"conclusion": "failure", "receipt": None, "attempts": [attempt(run_id, fault=FAULT)]} | changes)


@pytest.mark.parametrize("failed", [
    {"conclusion": "failure", "receipt": FAILED_CHECKS}, {"receipt": FAILED_CHECKS}, {"receipt": None},
    {"conclusion": "failure", "receipt": None}, {"conclusion": "cancelled", "receipt": None},
    {"attempts": [attempt(1), attempt(1, conclusion="success")]}],
    ids=["failed checks", "a green run with failed checks", "no receipt", "no record", "cancelled", "a failed attempt"])
@pytest.mark.parametrize("started", ["2026-06-01T10:00:00Z", "2026-12-09T10:00:00Z"], ids=["long ago", "in the window"])
def test_a_later_pass_does_not_hide_a_failed_run_of_the_candidate(failed, started):
    result = verdict("aot-soak", [soak(1, 9, **failed | {"run_started_at": started}), soak(2, 10)])
    assert result["status"] == "FAIL" and "/1 did not pass" in result["reason"]


def test_one_run_lost_to_the_rig_is_retried_once_and_both_runs_are_shown():
    result = verdict("aot-soak", [lost_soak(1, 9), soak(2, 10)])
    assert result["status"] == "PASS" and result["retries"] == [{
        "workflow": "gate-rc2-aot-soak.yml", "failedRun": "https://github.com/run/1", "problem": "run conclusion failure",
        "fault": FAULT, "retryRun": soak(2, 10)["html_url"]}]
    report = promise.render_markdown({"candidateId": "x", "admissible": True, "rows": [result], "limits": [], "blockingLimits": []})
    assert "https://github.com/run/1" in report and FAULT in report
    assert "one full retry is allowed" in verdict("aot-soak", [lost_soak(1, 9)])["reason"]
    assert verdict("aot-soak", [lost_soak(3, 8), lost_soak(1, 9), soak(2, 10)])["status"] == "FAIL"


def test_the_workflows_of_one_case_share_its_one_retry():
    row = ROWS["supply"]
    first, second = row["producer"]["workflows"]
    earlier = {"run_started_at": "2026-12-09T10:00:00Z", "updated_at": "2026-12-09T11:00:00Z", "conclusion": "failure",
               "receipt": None}
    records = {name: {"gaps": [], "runs": [run("supply", name, number), run(
        "supply", name, number + 10, **earlier, attempts=[attempt(number + 10, fault=FAULT)])]}
        for number, name in enumerate((first, second), 1)}
    assert "2 attempts did not pass" in promise.evaluate_row(row, records, ADMISSION)["reason"]
    records[second]["runs"].pop()
    assert promise.evaluate_row(row, records, ADMISSION)["status"] == "PASS"


def test_a_gap_in_the_history_is_red():
    row = built_row("aot-soak")
    record = {"gate-rc2-aot-soak.yml": {"runs": [soak(2, 10)], "gaps": ["runs are missing on GitHub"]}}
    assert "runs are missing on GitHub" in promise.evaluate_row(row, record, ADMISSION)["reason"]


def soak_of_another_candidate(run_id: int, day: int, **changes) -> dict:
    return soak(run_id, day, **{"display_title": f"AOT soak {OTHER}", "receipt": None, "conclusion": "failure",
                                "server": "same", "attempts": [attempt(run_id)]} | changes)


@pytest.mark.parametrize(("changes", "status"), [
    ({}, "FAIL"), ({"server": "unknown"}, "FAIL"),
    ({"conclusion": "success", "receipt": {"status": "fail"}, "attempts": []}, "FAIL"),
    ({"conclusion": "success", "attempts": [attempt(1), attempt(1, conclusion="success")]}, "FAIL"),
    ({"attempts": [attempt(1, fault=FAULT)]}, "PASS"), ({"server": "other"}, "PASS"),
    ({"conclusion": "success", "attempts": []}, "PASS"), ({"status": "in_progress", "conclusion": None}, "PASS"),
    ({"attempts": [attempt(1, neverBegan="cancelled before any step ran")]}, "PASS")],
    ids=["same image", "unknown image", "failed checks", "failed attempt", "a rig fault", "another image", "it passed",
         "it still runs", "it never began"])
def test_a_failure_follows_the_server_image_to_the_next_candidate(changes, status):
    result = verdict("aot-soak", [soak_of_another_candidate(1, 9, **changes), soak(2, 10)])
    assert result["status"] == status
    assert status == "PASS" or f"AOT soak {OTHER} failed with" in result["reason"] or "run conclusion failure" in result["reason"]


def test_a_later_failure_of_the_server_image_undoes_a_pass_until_it_is_retried():
    later = soak_of_another_candidate(3, 10, run_started_at="2026-12-10T12:00:00Z", updated_at="2026-12-10T12:30:00Z",
                                      attempts=[attempt(3, fault=FAULT)])
    assert "one full retry is allowed" in verdict("aot-soak", [soak(2, 10), later])["reason"]


def test_a_run_that_never_began_is_listed_but_is_no_attempt():
    idle = soak(3, 10, conclusion="failure", receipt=None, run_started_at="2026-12-10T12:00:00Z",
                attempts=[attempt(3, neverBegan="its inputs were refused")])
    listed = [{"run": "https://github.com/run/3", "actor": "someone", "reason": "its inputs were refused"}]
    result = verdict("aot-soak", [idle, lost_soak(1, 8), soak(2, 10)])
    assert result["status"] == "PASS" and result["notCounted"] == listed
    assert "https://github.com/run/3 by someone, its inputs were refused" in promise.render_markdown(
        {"candidateId": "x", "admissible": True, "rows": [result], "limits": [], "blockingLimits": []})
    alone = verdict("aot-soak", [idle])
    assert alone["status"] == "FAIL" and alone["notCounted"] == listed


def test_a_failure_on_another_branch_is_listed():
    elsewhere = soak(1, 9, conclusion="failure", receipt=None, head_branch="feature", triggering_actor={"login": "someone"},
                     server="same")
    result = verdict("aot-soak", [elsewhere, soak(2, 10)])
    assert result["status"] == "PASS" and result["notCounted"][0]["reason"] == "it ran on feature, not trunk"


def aged(row_id: str, ended: dt.datetime) -> list[dict]:
    """A passing run of each of the row's workflows, that ended at this moment."""
    observed, started = (f"{ended - dt.timedelta(minutes=back):%Y-%m-%dT%H:%M:%SZ}" for back in (10, 60))
    return [run(row_id, workflow, run_started_at=started, updated_at=f"{ended:%Y-%m-%dT%H:%M:%SZ}", head_sha=CANDIDATE.server_sha,
                receipt=receipt(row_id, observedAt=observed)) for workflow in built_row(row_id)["producer"]["workflows"]]


def aged_verdict(row_id: str, days: float, narrowed: dt.timedelta | None = None) -> dict:
    row = built_row(row_id)
    record = {found["path"].rsplit("/", 1)[1]: history(row_id, [found]) for found in aged(row_id, NOW - dt.timedelta(days=days))}
    return promise.evaluate_row(row, record, dataclasses.replace(ADMISSION, narrowed=narrowed))


DECLARED = {"install": 7, "journey-installed": 7, "clients-through-waf": 7, "runs-itself": 7, "live-regression": 7,
            "exploratory": 7, "full-ci": "sourceCommit", "cite": "serverDigest", "aot-regression": "serverDigest",
            "aot-soak": "serverDigest", "security-regression": "serverDigest", "agent-default-deny": "serverDigest",
            "sdk-contract": 7, "supply": 2, "security-open-high": 2}


def test_every_row_declares_how_long_its_evidence_counts():
    assert {name: row["producer"].get("expiresAfterDays") or row["producer"]["boundTo"] for name, row in ROWS.items()} == DECLARED


@pytest.mark.parametrize("row_id", [name for name in DECLARED if name != promise.SECURITY_SUMMARY_ROW])
def test_evidence_expires_after_the_days_its_row_declares_and_bound_evidence_never_does(row_id):
    if isinstance(DECLARED[row_id], str):
        assert aged_verdict(row_id, 100)["status"] == "PASS"
        assert aged_verdict(row_id, 100, dt.timedelta(days=1))["status"] == "PASS"
        return
    assert aged_verdict(row_id, DECLARED[row_id] - 0.1)["status"] == "PASS"
    assert "older than the row allows" in aged_verdict(row_id, DECLARED[row_id] + 0.1)["reason"]
    assert "older than the row allows" in aged_verdict(row_id, 1.1, dt.timedelta(days=1))["reason"]
    assert "older than the row allows" in aged_verdict(row_id, DECLARED[row_id] + 0.1, dt.timedelta(days=30))["reason"]


@pytest.mark.parametrize(("days", "status"), [(1.9, "PASS"), (2.1, "FAIL"), (-0.1, "FAIL")])
def test_the_count_of_open_findings_expires_after_two_days_and_cannot_be_from_the_future(days, status):
    supplied = receipt(promise.SECURITY_SUMMARY_ROW, observedAt=f"{NOW - dt.timedelta(days=days):%Y-%m-%dT%H:%M:%SZ}")
    [actor] = promise.SECURITY_SUMMARY_ACTORS
    record = {promise.MANIFEST_INPUT: {"actor": actor, "receipt": supplied}}
    assert promise.evaluate_row(ROWS[promise.SECURITY_SUMMARY_ROW], record, ADMISSION)["status"] == status


@pytest.mark.parametrize("age", [{}, {"expiresAfterDays": 7, "boundTo": "serverDigest"}, {"expiresAfterDays": 0},
                                 {"expiresAfterDays": True}, {"boundTo": "forever"}, {"boundTo": None}])
def test_a_row_that_does_not_say_how_long_its_evidence_counts_is_refused(age):
    contract = copy.deepcopy(promise.load_contract())
    producer = contract["rows"][0]["producer"]
    del producer["expiresAfterDays"]
    producer.update(age)
    assert any(problem.startswith("row install: ") for problem in promise.contract_problems(contract))


@pytest.mark.parametrize(("row_id", "bound", "problem"), [
    ("supply", "serverDigest", "can go stale"), ("install", "serverDigest", "can go stale"), ("sdk-contract", "serverDigest", "can go stale"),
    ("full-ci", "serverDigest", "must be sourceCommit"), ("cite", "sourceCommit", "must be serverDigest")])
def test_only_a_row_that_tests_the_exact_server_may_have_no_age(row_id, bound, problem):
    contract = copy.deepcopy(promise.load_contract())
    producer = next(row["producer"] for row in contract["rows"] if row["id"] == row_id)
    producer.pop("expiresAfterDays", None)
    producer["boundTo"] = bound
    assert any(found.startswith(f"row {row_id}: ") and problem in found for found in promise.contract_problems(contract))


def test_a_run_outside_trunk_or_the_window_fails():
    workflow = "candidate-round.yml"
    assert "no run names this candidate" in verdict("install", [run("install", workflow, head_branch="feature")])["reason"]
    fork = run("install", workflow, head_repository={"full_name": "someone/honua-release"})
    assert "trusted trunk run" in verdict("install", [fork])["reason"]
    old = run("install", workflow, run_started_at="2026-11-01T10:00:00Z", updated_at="2026-11-01T11:00:00Z",
              receipt=receipt("install", observedAt="2026-11-01T10:30:00Z"))
    assert "older than the row allows" in verdict("install", [old])["reason"]


def test_every_producer_of_a_multi_workflow_row_must_pass():
    row = ROWS["sdk-contract"]
    first, second = row["producer"]["workflows"]
    records = {first: {"runs": [run("sdk-contract", first)], "gaps": []}, second: {"runs": [], "gaps": []}}
    result = promise.evaluate_row(row, records, ADMISSION)
    assert result["reason"] == f"{second}: no run names this candidate"
    records[second]["runs"] = [run("sdk-contract", second, 2)]
    assert promise.evaluate_row(row, records, ADMISSION)["status"] == "PASS"


def test_a_planned_producer_fails_closed():
    result = promise.evaluate_row(ROWS["install"], {}, ADMISSION)
    assert result == {"id": "install", "group": "fresh-install", "status": "FAIL",
                      "reason": "producer is not built yet"}


def test_security_summary_needs_a_trusted_actor_and_zero_findings():
    row = ROWS[promise.SECURITY_SUMMARY_ROW]
    supplied = {"actor": "mikemcdougall", "receipt": receipt(row["id"])}
    assert promise.evaluate_row(row, {promise.MANIFEST_INPUT: supplied}, ADMISSION)["status"] == "PASS"
    untrusted = {**supplied, "actor": "someone-else"}
    assert promise.evaluate_row(row, {promise.MANIFEST_INPUT: untrusted}, ADMISSION)["status"] == "FAIL"
    found = {**supplied, "receipt": receipt(row["id"], openHighFindings=1)}
    assert "not zero" in promise.evaluate_row(row, {promise.MANIFEST_INPUT: found}, ADMISSION)["reason"]


CONTRACT_SPOILERS = {
    "a row can be waived": lambda contract: contract["rows"][0].update(waiver={"reason": "accepted"}),
    "a row's producer is excused": lambda contract: contract["rows"][0]["producer"].update(excused=True),
    "the contract carries rulings": lambda contract: contract.update(rulings=[]),
}


@pytest.mark.parametrize("spoil", CONTRACT_SPOILERS.values(), ids=CONTRACT_SPOILERS.keys())
def test_a_contract_with_a_field_nobody_defined_is_refused(spoil, tmp_path):
    contract = copy.deepcopy(CONTRACT)
    spoil(contract)
    path = tmp_path / "promise.json"
    path.write_text(json.dumps(contract))
    with pytest.raises(ValueError, match="unknown fields"):
        promise.load_contract(path)


def test_a_passing_receipt_that_reports_a_problem_is_refused():
    assert "reports ['a write was lost']" in verdict("aot-soak", problems=["a write was lost"])["reason"]


def test_a_passing_row_is_dated_by_its_oldest_receipt():
    row = built_row("supply")
    observed = dict(zip(row["producer"]["workflows"], ("2026-12-10T10:20:00Z", "2026-12-10T10:10:00Z"), strict=True))
    record = {workflow: history("supply", [run("supply", workflow, receipt=receipt("supply", observedAt=at))]) for workflow, at in observed.items()}
    result = promise.evaluate_row(row, record, ADMISSION)
    assert (result["status"], result["observedAt"]) == ("PASS", "2026-12-10T10:10:00Z")


def test_an_admission_is_blocked_unless_somebody_showed_that_the_testers_were_checked():
    assert promise.Admission(CANDIDATE, NOW).blocking_limits == (promise.UNCHECKED_TESTERS,)


def test_contract_rejects_a_missing_row_or_a_row_without_observed_identities():
    doc = json.loads(promise.CONTRACT.read_text())
    doc["rows"] = doc["rows"][:-1]
    assert promise.contract_problems(doc)
    doc = json.loads(promise.CONTRACT.read_text())
    doc["rows"][0]["observes"] = []
    assert any("observes" in problem for problem in promise.contract_problems(doc))


COMMIT = CANDIDATE.server_sha
OTHER_COMMIT = "6" * 40


def full_ci(run_id: int = 1, **changes) -> dict:
    return run("full-ci", "ci.yml", run_id, **{"head_sha": COMMIT, "display_title": f"CI full  candidate {CANDIDATE.id}",
                                               **changes})


def scheduled(run_id: int = 2, **changes) -> dict:
    return full_ci(run_id, **{"event": "schedule", "display_title": "CI full ", "receipt": None, **changes})


def test_full_ci_passes_on_the_candidate_commit_whatever_other_commits_did():
    others = [scheduled(run_id, head_sha=OTHER_COMMIT, event="workflow_dispatch", conclusion=conclusion,
                        run_started_at="2026-12-10T11:30:00Z", updated_at="2026-12-10T11:40:00Z")
              for run_id, conclusion in enumerate(("failure", "cancelled", None), start=2)]
    result = verdict("full-ci", [full_ci(), *others])
    assert result["status"] == "PASS" and result["runs"] == ["https://github.com/honua-io/x/actions/runs/1"]


@pytest.mark.parametrize("runs", [[], [full_ci(head_sha=OTHER_COMMIT)], [full_ci(head_sha=None)], [scheduled()],
                                  [scheduled(display_title="CI affected ", conclusion="cancelled", failed_jobs=[])],
                                  [full_ci(display_title=f"CI routed  candidate {CANDIDATE.id}")]],
                         ids=["no run", "another commit's pass", "a run with no commit", "a pass without a receipt",
                              "a superseded partial run", "a routed run"])
def test_full_ci_without_a_candidate_run_on_the_commit_is_not_run(runs):
    assert verdict("full-ci", runs)["status"] == promise.NOT_RUN


@pytest.mark.parametrize("changes", [
    {"conclusion": "failure"}, {"conclusion": "cancelled"}, {"conclusion": "timed_out"}, {"conclusion": "skipped"},
    {"conclusion": None}, {"status": "in_progress", "conclusion": None}, {"status": "queued", "conclusion": None},
    {"earlier_conclusions": ["failure"]}, {"earlier_conclusions": ["cancelled"]}, {"earlier_conclusions": [None]},
    {"display_title": "CI affected ", "conclusion": "failure"},
    {"display_title": "CI affected ", "conclusion": "cancelled"},
    {"display_title": "CI affected ", "conclusion": "cancelled", "failed_jobs": ["Server Tests (Core 1)"]},
    {"display_title": "CI affected ", "conclusion": "cancelled", "failed_jobs": [], "earlier_conclusions": ["failure"]},
    {"display_title": "CI affected deferred ", "conclusion": "cancelled", "failed_jobs": []},
    {"display_title": "CI routed ", "conclusion": "cancelled", "failed_jobs": []}])
@pytest.mark.parametrize("started", ["2026-12-10T08:00:00Z", "2026-12-10T11:30:00Z"], ids=["before", "after"])
def test_no_pass_hides_an_unsuccessful_run_on_the_same_commit(started, changes):
    spoiler = scheduled(run_started_at=started, updated_at=started, **changes)
    assert verdict("full-ci", [full_ci(), spoiler])["status"] == "FAIL"


@pytest.mark.parametrize("changes", [
    {"receipt": None}, {"receipt": receipt("full-ci", checks={"total": 5, "failed": 1})}, {"head_branch": "fix/x"},
    {"receipt": receipt("full-ci", observed={"serverDigest": "sha256:" + "9" * 64})}, {"event": "pull_request"},
    {"run_started_at": "2026-11-10T10:00:00Z", "updated_at": "2026-11-10T11:00:00Z"}])
def test_a_green_candidate_run_still_needs_a_valid_receipt_from_a_trusted_run(changes):
    assert verdict("full-ci", [full_ci(**changes)])["status"] == "FAIL"


def test_full_ci_fails_when_the_history_or_the_commit_is_unknown():
    row = built_row("full-ci")
    unknown = promise.Admission(promise.Candidate(CANDIDATE.id, CANDIDATE.identities, None), NOW)
    assert promise.evaluate_row(row, {"ci.yml": None}, ADMISSION)["status"] == "FAIL"
    assert promise.evaluate_row(row, {"ci.yml": [full_ci(head_sha=None)]}, unknown)["status"] == "FAIL"


def test_a_row_that_was_not_run_is_not_admissible():
    report = promise.evaluate(CONTRACT, {"full-ci": {"ci.yml": []}}, ADMISSION)
    assert "full-ci" in report["red"] and report["admissible"] is False


def test_main_admits_nothing_without_receipts(tmp_path, monkeypatch):
    lock = tmp_path / "platform-lock.json"
    lock.write_bytes(LOCK_BYTES)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setattr(gate, "fetch_promise_records", lambda contract, token, admission: {})
    out = tmp_path / "gate-window.json"
    code = gate.main(["--platform-lock-file", str(lock), "--out", str(out), "--enforce"])
    written = json.loads(out.read_text())
    assert code == 1 and written["admissible"] is False and len(written["red"]) == 15
    assert written["candidate"] == {"server_sha": "5" * 40, "server_digest": SERVER_DIGEST,
                                    "platform_lock": CANDIDATE.id}


def test_no_other_file_changes_a_failed_row(tmp_path, monkeypatch):
    """The waiver file that an older checkout or a branch may still hold."""
    (tmp_path / "certification").mkdir()
    (tmp_path / "certification" / "rulings.v1.json").write_text(json.dumps({"schema": "honua.release-rulings/v1", "waivers": [
        {"row": "aot-soak", "candidateId": CANDIDATE.id, "reason": "accepted", "ruledOn": "2026-12-10"}]}))
    monkeypatch.setattr(promise, "ROOT", tmp_path)
    report = promise.evaluate(CONTRACT, {}, ADMISSION)
    assert "aot-soak" in report["red"] and not report["admissible"]
    assert {row["status"] for row in report["rows"]} <= {"FAIL", promise.NOT_RUN}


def test_a_dispatch_cannot_widen_the_window(tmp_path, monkeypatch):
    lock = tmp_path / "platform-lock.json"
    lock.write_bytes(LOCK_BYTES)
    monkeypatch.setenv("GH_TOKEN", "test-token")
    narrowed = []
    monkeypatch.setattr(gate, "fetch_promise_records", lambda contract, token, admission: narrowed.append(admission.narrowed) or {})
    out = tmp_path / "out.json"
    command = ["--platform-lock-file", str(lock), "--out", str(out), "--window-days"]
    assert gate.main([*command, "8"]) == 2 and not out.exists()
    assert gate.main([*command, "3"]) == 0 and out.exists()
    assert gate.main(command[:-1]) == 0 and narrowed == [dt.timedelta(days=3), None]


def test_main_requires_the_lock_file(tmp_path):
    with pytest.raises(SystemExit):
        gate.main(["--out", str(tmp_path / "out.json")])


def test_gate_release_promise_workflow_evaluates_v2_from_verified_lock():
    import yaml
    wf_path = promise.ROOT / ".github/workflows/gate-release-promise.yml"
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    steps = wf["jobs"]["promises"]["steps"]
    eval_step = next(s for s in steps if s.get("name") == "Evaluate authenticated live producer receipts")
    assert "tools/rc_gate_window.py" in eval_step["run"]
    assert "--enforce" in eval_step["run"]
    assert "tools/release_promise.py" not in eval_step["run"]
    assert any(s.get("uses") == "./.github/actions/candidate-lock" for s in steps)
    assert any("tools/round_receipts.py lock" in (s.get("run") or "") for s in steps)


def test_security_summary_v2_row_is_reusable_by_admitted_report_check():
    import release_promise as v1
    row = ROWS[promise.SECURITY_SUMMARY_ROW]
    supplied = {"actor": "mikemcdougall", "receipt": receipt(row["id"])}
    sec = promise.evaluate_row(row, {promise.MANIFEST_INPUT: supplied}, ADMISSION)
    assert sec["status"] == "PASS" and sec["actor"] == "mikemcdougall" and len(sec["summarySha256"]) == 64
    v2_report = {"schema": promise.REPORT_SCHEMA, "candidateId": CANDIDATE.id,
                 "candidate": {"server_sha": CANDIDATE.server_sha, "server_digest": SERVER_DIGEST,
                               "platform_lock": CANDIDATE.id},
                 "rows": [sec]}
    run_rec = {"actor": "mikemcdougall", "reports": [v2_report]}
    v1_candidate = gate.Candidate(CANDIDATE.server_sha, SERVER_DIGEST, CANDIDATE.id)
    assert v1._admitted_security_row_valid(run_rec, v1_candidate, NOW) == sec
    mismatched = {**v2_report, "candidateId": "sha256:" + "0" * 64}
    assert v1._admitted_security_row_valid({"actor": "mikemcdougall", "reports": [mismatched]}, v1_candidate, NOW) is None
