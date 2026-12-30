"""Every soak attempt of a candidate is found on GitHub, and one that is missing there is noticed."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from tools.live_failure_suite.soak.candidate_runs import (
    INSTALL_STEP, SOAK_STEP, VERDICT_STEPS, Candidate, CandidateRuns, RunSource, read_candidate)

DIGEST = "sha256:" + "a" * 64
IMAGE = f"registry.example.invalid/honua@{DIGEST}"
CANDIDATE = Candidate(IMAGE, "new")
DELETION = "Delete the install"
RAN = [(INSTALL_STEP, "success"), *((name, "failure") for name in VERDICT_STEPS)]


class FakeGitHub:
    def __init__(self) -> None:
        self.runs: list[dict] = [self.run(1, "Live failure suite (core / standard)", head_sha="old")]
        self.steps: dict[str, list[tuple[str, str]]] = {}
        self.expired: set[str] = set()
        self.missing_from_list = 0

    @staticmethod
    def run(number: int, title: str, **facts) -> dict:
        return {"id": number, "run_number": number, "display_title": title, "run_attempt": 1, "head_sha": "new",
                "head_branch": "trunk", "status": "completed", **facts}

    def soak(self, number: int, campaign: str = "rc3", image: str = IMAGE, **facts) -> None:
        self.runs.append(self.run(number, f"Soak {campaign}, part 1 of {image}", **facts))

    def read(self, path: str) -> dict:
        if "/workflows/" in path:
            page = int(path.rsplit("page=", 1)[1])
            return {"workflow_runs": self.runs[::-1][(page - 1) * 100:page * 100],
                    "total_count": len(self.runs) + self.missing_from_list}
        if "/jobs" in path:
            steps = self.steps.get(path.split("/runs/")[1].removesuffix("/jobs").replace("/attempts/", "-"), RAN)
            return {"jobs": [{"status": "completed", "conclusion": "failure" if steps else "cancelled", "steps": [
                {"name": name, "conclusion": conclusion} for name, conclusion in steps]}]}
        token = path.rsplit("live-failure-suite-", 1)[1]
        return {"artifacts": [{"id": token, "expired": token in self.expired}]}

    @staticmethod
    def download(path: str) -> bytes:
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("summary.json", json.dumps({"runToken": path.split("/")[-2]}))
        return content.getvalue()

    def found(self, asking: int | None = None) -> CandidateRuns:
        return read_candidate(CANDIDATE, RunSource("owner/repo", self.read, self.download, asking))


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


def tokens(attempts) -> list[str]:
    return sorted(item.token for item in attempts)


def test_every_attempt_counts_under_any_campaign_and_registry_name(github):
    github.soak(2, run_attempt=2)
    github.soak(3, "renamed")
    github.soak(4, image=f"another.example.invalid/copy@{DIGEST}")
    github.soak(5, image=IMAGE.replace("a" * 64, "b" * 64))
    found = github.found()
    assert tokens(found.attempts) == ["2-1", "2-2", "3-1", "4-1"] and not found.gaps
    assert found.attempts[0].summary["runToken"] == found.attempts[0].token
    assert {item.campaign for item in found.attempts} == {"rc3", "renamed"}


def test_attempts_at_another_commit_are_kept_apart(github):
    github.soak(2, head_sha="old")
    github.soak(3)
    found = github.found()
    assert (tokens(found.attempts), tokens(found.of_other_commits)) == (["3-1"], ["2-1"])


def test_only_trunk_can_have_run_a_soak(github):
    github.soak(2, head_branch="a-branch")
    assert not github.found().attempts


def test_a_failed_step_and_an_expired_report_are_noted(github):
    github.soak(2)
    github.steps["2-1"] = [*RAN, (DELETION, "failure")]
    github.expired.add("2-1")
    [found] = github.found().attempts
    assert (found.failed_steps, found.summary, found.is_finished) == ((DELETION,), None, True)


@pytest.mark.parametrize("steps", [
    [], [("Validate inputs", "failure"), (INSTALL_STEP, "skipped"), (SOAK_STEP, "skipped")]])
def test_a_run_that_never_created_its_install_is_no_attempt(github, steps):
    github.soak(2)
    github.steps["2-1"] = steps
    assert not github.found().attempts
    github.runs[-1]["status"] = "in_progress"
    assert tokens(github.found().attempts) == ["2-1"]


def test_a_run_whose_install_failed_is_an_attempt(github):
    github.soak(2)
    github.steps["2-1"] = [(INSTALL_STEP, "failure"), (SOAK_STEP, "skipped")]
    [found] = github.found().attempts
    assert found.failed_steps == (INSTALL_STEP,)


def test_more_runs_than_one_page_are_read(github):
    github.soak(2)
    github.runs += [github.run(number, "Live failure suite (core / standard)") for number in range(3, 210)]
    found = github.found()
    assert tokens(found.attempts) == ["2-1"] and not found.gaps


def test_a_list_shorter_than_githubs_own_count_is_a_gap(github):
    github.soak(2)
    github.missing_from_list = 1
    assert "GitHub counts 3 runs, but 2 were read" in github.found().gaps


@pytest.mark.parametrize("numbers, asking, missing", [
    ((3, 5), None, "2, 4"), ((2, 3), 6, "4, 5"), ((2, 3), 4, ""), ((2, 3), None, "")])
def test_a_deleted_run_leaves_a_gap_in_the_numbers(github, numbers, asking, missing):
    for number in numbers:
        github.soak(number)
    gaps = github.found(asking).gaps
    assert (gaps[0].endswith(f"numbers {missing}") if missing else not gaps), gaps


def test_a_run_deleted_before_the_candidate_existed_does_not_matter(github):
    github.runs.append(github.run(3, "Live failure suite (core / standard)", head_sha="old"))
    github.soak(4)
    assert not github.found().gaps
