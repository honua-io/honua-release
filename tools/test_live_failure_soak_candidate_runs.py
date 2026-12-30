"""Every attempt of every part that soaked an image is found on GitHub, and what is missing or did not count is named."""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from tools.live_failure_suite.soak import candidate_runs
from tools.live_failure_suite.soak.candidate_runs import (
    INSTALL_STEP, SOAK_STEP, VERDICT_STEPS, ImageRuns, RunSource, ServerImage, install_id, read_image_runs,
    read_server_image)

DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
IMAGE = ServerImage(DIGEST, "1" * 40)
DELETION = "Delete the install"
RAN = [(INSTALL_STEP, "success"), *((name, "failure") for name in VERDICT_STEPS)]
REFUSED = [("Reserve the account", "failure"), (INSTALL_STEP, "skipped"), (SOAK_STEP, "skipped")]


class FakeGitHub:
    def __init__(self) -> None:
        self.runs: list[dict] = []
        self.jobs: dict[int, list[dict]] = {}
        self.expired: set[str] = set()
        self.uncounted_runs = self.uncounted_jobs = 0
        self.add_run(1, "Live failure suite (core / standard)")

    def add_run(self, number: int, title: str = "Soak, standard", **facts) -> None:
        self.runs.append({
            "id": number, "run_number": number, "display_title": title, "run_attempt": 1, "head_sha": f"c{number}",
            "head_branch": "trunk", "status": "completed", "conclusion": "failure", **facts})
        self.jobs[number] = [self.job("matrix", 1, [])]

    def job(self, name: str, attempt: int, steps: list[tuple[str, str]], **facts) -> dict:
        number = sum(map(len, self.jobs.values())) + 1
        return {"id": number, "name": name, "run_attempt": attempt, "started_at": f"t{number}", "status": "completed",
                "conclusion": "failure", "steps": [{"name": step, "conclusion": end} for step, end in steps], **facts}

    def add_part(self, run: int, part: int, attempt: int = 1, **facts) -> dict:
        image, steps = facts.pop("image", IMAGE), facts.pop("steps", RAN)
        job = self.job(f"soak part {part} of 2, {image.digest}, source {image.source}", attempt, steps, **facts)
        self.jobs[run].append(job)
        return job

    def read(self, path: str) -> dict:
        if "/workflows/" in path:
            return self.page(path, "workflow_runs", (self.runs[::-1], self.uncounted_runs))
        if "/jobs?" in path:
            assert "filter=all" in path
            return self.page(path, "jobs", (self.jobs[int(path.split("/")[5])], self.uncounted_jobs))
        if "/attempts/" in path:
            return {"actor": {"login": "someone"}, "triggering_actor": {"login": f"asker-{path.rsplit('/', 1)[1]}"}}
        token = path.rsplit("live-failure-suite-", 1)[1]
        return {"artifacts": [{"id": token, "expired": token in self.expired}]}

    @staticmethod
    def page(path: str, key: str, found: tuple[list[dict], int]) -> dict:
        items, uncounted = found
        number = int(path.rsplit("page=", 1)[1])
        return {key: items[(number - 1) * 100:number * 100], "total_count": len(items) + uncounted}

    @staticmethod
    def download(path: str) -> bytes:
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w") as archive:
            archive.writestr("summary.json", json.dumps({"runToken": path.split("/")[-2]}))
        return content.getvalue()

    def found(self, asking: int | None = None) -> ImageRuns:
        return read_image_runs(IMAGE, RunSource("owner/repo", self.read, self.download, asking))


@pytest.fixture
def github() -> FakeGitHub:
    subject = FakeGitHub()
    subject.add_run(2)
    return subject


def tokens(found: ImageRuns) -> list[str]:
    return sorted(item.token for item in found.attempts)


def test_every_attempt_of_every_part_counts_at_every_commit(github):
    github.add_part(2, 1)
    github.add_part(2, 2)
    github.add_part(2, 2, 2)
    github.add_run(3, head_sha="another")
    github.add_part(3, 1)
    found = github.found()
    assert tokens(found) == ["201-1", "202-1", "202-2", "301-1"] and not found.gaps and not found.not_counted
    assert {item.commit for item in found.attempts} == {"c2", "another"}
    assert found.attempts[0].summary["runToken"] == found.attempts[0].token


def test_a_job_that_github_copies_into_a_later_attempt_counts_once(github):
    good = github.add_part(2, 1)
    github.add_part(2, 2)
    github.jobs[2] += [{**good, "id": 90, "run_attempt": 2}]
    github.add_part(2, 2, 2)
    assert tokens(github.found()) == ["201-1", "202-1", "202-2"]


def test_an_image_built_again_from_the_same_source_keeps_its_attempts(github):
    github.add_part(2, 1, image=ServerImage(OTHER_DIGEST, IMAGE.source))
    github.add_part(2, 2, image=ServerImage(OTHER_DIGEST, IMAGE.source), steps=REFUSED)
    found = github.found()
    assert [item.image.digest for item in found.attempts] == [OTHER_DIGEST] and len(found.not_counted) == 1


@pytest.mark.parametrize("sources, is_known", [
    ({"amd64": "1" * 40, "arm64": "1" * 40}, True), ({"amd64": "1" * 40, "arm64": "2" * 40}, False),
    ({"amd64": None}, False), ({"amd64": "main"}, False), ({}, False)])
def test_the_source_of_an_image_is_read_from_its_registry(sources, is_known, monkeypatch):
    asked = []
    monkeypatch.setattr(
        candidate_runs, "registry_image_revisions", lambda *image: asked.append(image) or sources)
    address = f"registry.example.invalid/honua@{DIGEST}"
    if is_known:
        assert read_server_image(address) == IMAGE and asked == [("registry.example.invalid/honua", DIGEST)]
        return
    with pytest.raises(ValueError, match="does not name the one commit"):
        read_server_image(address)


def test_another_server_is_kept_apart_and_a_branch_is_left_out(github):
    other = ServerImage(OTHER_DIGEST, "2" * 40)
    github.add_part(2, 1, image=other)
    github.add_part(2, 2, image=other, steps=REFUSED)
    github.add_run(3, head_branch="a-branch")
    github.add_part(3, 1)
    found = github.found()
    assert not found.attempts and not found.not_counted
    assert [(item.token, item.image) for item in found.of_other_servers] == [("201-1", other)]


def test_a_failed_step_and_an_expired_report_are_noted(github):
    github.add_part(2, 1, steps=[*RAN, (DELETION, "failure")])
    github.expired.add("201-1")
    [found] = github.found().attempts
    assert (found.failed_steps, found.summary, found.is_finished) == ((DELETION,), None, True)


@pytest.mark.parametrize("facts, reason", [
    ({"steps": REFUSED}, "it ended before it began to create its install, at: Reserve the account"),
    ({"steps": [], "conclusion": "cancelled"}, "it ended before its first step")])
def test_a_part_that_never_began_to_create_its_install_is_listed_with_its_reason_and_actor(github, facts, reason):
    github.add_part(2, 1, 3, **facts)
    found = github.found()
    assert not found.attempts
    assert [item.to_dict() for item in found.not_counted] == [{
        "runId": 2, "attempt": 3, "part": 1, "commit": "c2", "actor": "asker-3",
        "conclusion": facts.get("conclusion", "failure"), "reason": reason}]


@pytest.mark.parametrize("facts", [
    {"steps": []}, {"steps": REFUSED, "status": "in_progress"}, {"steps": REFUSED[:2]},
    {"steps": [(INSTALL_STEP, "failure"), (SOAK_STEP, "skipped")]}])
def test_a_part_that_may_have_begun_to_create_its_install_is_an_attempt(github, facts):
    github.add_part(2, 1, **facts)
    found = github.found()
    assert tokens(found) == ["201-1"] and not found.not_counted
    assert found.attempts[0].is_finished is ("status" not in facts)


def test_a_run_that_ended_before_any_part_is_listed(github):
    [found] = github.found().not_counted
    assert (found.run_id, found.part, found.actor, found.reason) == (2, None, "asker-1", "it ended before any part had a job")


def test_more_than_one_page_is_read(github):
    for part in range(1, 131):
        github.add_part(2, part)
    for number in range(3, 210):
        github.add_run(number, "Live failure suite (core / standard)")
    found = github.found()
    assert len(found.attempts) == 130 and not found.gaps


def test_a_list_shorter_than_githubs_own_count_is_a_gap(github):
    github.add_part(2, 1)
    github.uncounted_runs = github.uncounted_jobs = 1
    assert github.found().gaps == [
        "GitHub counts 3 runs, but 2 were read", "GitHub counts 3 jobs of run 2, but 2 were read"]


@pytest.mark.parametrize("numbers, asking, missing", [
    ((3, 5), None, "2, 4"), ((2, 3), 6, "4, 5"), ((2, 3), 4, ""), ((2, 3), None, "")])
def test_a_deleted_run_leaves_a_gap_in_the_numbers(numbers, asking, missing):
    github = FakeGitHub()
    for number in numbers:
        github.add_run(number)
        github.add_part(number, 1)
    gaps = github.found(asking).gaps
    assert (gaps[0].endswith(f"numbers {missing}") if missing else not gaps), gaps


def test_a_run_deleted_before_the_images_first_soak_does_not_matter():
    github = FakeGitHub()
    github.add_run(3, "Live failure suite (core / standard)")
    github.add_run(4)
    github.add_part(4, 1)
    assert not github.found().gaps


def test_the_number_of_an_install_is_never_taken_for_an_account():
    assert len(install_id("5" * 11, 3)) == 13
