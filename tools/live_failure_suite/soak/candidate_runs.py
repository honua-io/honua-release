"""Reads every soak attempt of a server from GitHub, so that nobody chooses which ones count."""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import json
import re
import subprocess
from typing import Any, Callable, Iterable
from urllib.parse import quote
import zipfile

from image_platforms import registry_image_revisions

WORKFLOW = "live-failure-suite.yml"
TRUNK = "trunk"
SOAK_TITLE = "Soak, "
# GitHub fixes a run's title when it is dispatched, so the title tells a dry run also when a runner is lost midway.
DRY_RUN_TITLE = ", dry run"
# The image is known only once the plan has run, so it is in the name of each part's job and not in the run's title.
PART_JOB_RE = re.compile(r"soak part (?P<part>\d+) of (?P<parts>\d+), (?P<digest>sha256:[0-9a-f]{64}), "
                         r"source (?P<source>[0-9a-f]{40})")
INSTALL_STEP = "Create the install this run will break"
EXPERIMENTS_STEP = "Create the experiments scoped to that install"
SOAK_STEP = "Soak the install in random faults"
CHECK_STEP = "Enforce the verdict on this part"
# Red whenever the soak's own summary is, which says why.
VERDICT_STEPS = (SOAK_STEP, CHECK_STEP)
PAGE_ITEMS = 100


def digest_of(image: str) -> str:
    """The rest of an image's address may name an account and is never shown."""
    return image.rpartition("@")[2]


def install_id(run_id: int | str, part: int) -> str:
    """Two digits for the part, so that the number never has the twelve digits that are redacted as an account's."""
    return f"{run_id}{part:02d}"


@dataclass(frozen=True)
class ServerImage:
    digest: str
    # The commit of the server it was built from. Building it again gives another digest but the same product.
    source: str

    def is_same_product(self, other: "ServerImage") -> bool:
        return self.source == other.source


def read_server_image(address: str) -> ServerImage:
    """From the registry, so that nobody chooses which source an image is said to have."""
    coordinate, _, digest = address.rpartition("@")
    sources = set(registry_image_revisions(coordinate, digest).values())
    [source] = sources if len(sources) == 1 else [None]
    if not re.fullmatch(r"[0-9a-f]{40}", source or ""):
        raise ValueError(f"image {digest} does not name the one commit of the server it was built from")
    return ServerImage(digest, source)


@dataclass(frozen=True)
class RunSource:
    repository: str
    read: Callable[[str], Any]
    download: Callable[[str], bytes]
    # The number of the run that asks; a deleted run before it leaves a gap. None outside the workflow.
    asking_run_number: int | None = None

    def every_page(self, path: str, key: str) -> tuple[list[dict[str, Any]], int]:
        """Each item once, and how many GitHub says there are."""
        items: dict[int, dict[str, Any]] = {}
        number = 0
        while True:
            number += 1
            page = self.read(f"repos/{self.repository}/actions/{path}per_page={PAGE_ITEMS}&page={number}")
            items.update((item["id"], item) for item in page[key])
            if len(page[key]) < PAGE_ITEMS:
                return list(items.values()), page["total_count"]


@dataclass(frozen=True)
class PartAttempt:
    run_id: int
    commit: str
    part: int
    attempt: int
    image: ServerImage
    is_finished: bool
    # Steps that failed for another reason than the verdict of the soak.
    failed_steps: tuple[str, ...]
    summary: dict[str, Any] | None

    @property
    def token(self) -> str:
        return f"{install_id(self.run_id, self.part)}-{self.attempt}"


@dataclass(frozen=True)
class NotCounted:
    """A run, or a part of one, that by GitHub's own record created no install and so tested nothing."""

    run_id: int
    attempt: int
    part: int | None
    commit: str
    actor: str
    conclusion: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"runId": self.run_id, "attempt": self.attempt, "part": self.part, "commit": self.commit,
                "actor": self.actor, "conclusion": self.conclusion, "reason": self.reason}


@dataclass
class ImageRuns:
    attempts: list[PartAttempt] = field(default_factory=list)
    not_counted: list[NotCounted] = field(default_factory=list)
    # Attempts of servers built from other commits. They are shown and decide nothing.
    of_other_servers: list[PartAttempt] = field(default_factory=list)
    # Why runs may be missing here.
    gaps: list[str] = field(default_factory=list)


def gh_json(path: str) -> Any:
    return json.loads(gh_bytes(path))


def gh_bytes(path: str) -> bytes:
    return subprocess.run(["gh", "api", path], check=True, capture_output=True, stdin=subprocess.DEVNULL).stdout


def read_image_runs(image: ServerImage, source: RunSource) -> ImageRuns:
    """At every commit. A branch cannot assume the role that injects faults, so only trunk's runs can have soaked."""
    runs, total = source.every_page(f"workflows/{WORKFLOW}/runs?", "workflow_runs")
    found = ImageRuns()
    if total != len(runs):
        found.gaps.append(f"GitHub counts {total} runs, but {len(runs)} were read")
    for run in runs:
        if run["head_branch"] == TRUNK and run["display_title"].startswith(SOAK_TITLE):
            _read_run(source, run, (image, found))
    if deleted := _deleted_runs(runs, {item.run_id for item in found.attempts}, source.asking_run_number):
        numbers = ", ".join(map(str, deleted))
        found.gaps.append(f"runs are missing on GitHub, so their results are unknown: numbers {numbers}")
    return found


def _deleted_runs(runs: Iterable[dict[str, Any]], own_ids: set[int], asking: int | None) -> list[int]:
    """GitHub numbers the runs of a workflow without a gap. Runs before the image's first soak say nothing about it,
    except one deleted right before that."""
    numbers = {run["run_number"] for run in runs}
    own = [run["run_number"] for run in runs if run["id"] in own_ids]
    if not own:
        return []
    before = max((number for number in numbers if number < min(own)), default=0)
    return [number for number in range(before + 1, max(*numbers, asking or 0)) if number not in numbers]


def _read_run(source: RunSource, run: dict[str, Any], wanted: tuple[ServerImage, ImageRuns]) -> None:
    image, found = wanted
    jobs, total = source.every_page(f"runs/{run['id']}/jobs?filter=all&", "jobs")
    if total != len(jobs):
        found.gaps.append(f"GitHub counts {total} jobs of run {run['id']}, but {len(jobs)} were read")
    parts = [(job, name) for job in _executed(jobs) if (name := PART_JOB_RE.fullmatch(job["name"]))]
    if not parts:
        reason = "it ended before any part had a job" if run["status"] == "completed" else "no part has a job yet"
        found.not_counted.append(_not_counted(source, run, (run["run_attempt"], None, run["conclusion"], reason)))
    for job, name in parts:
        is_of_image = image.is_same_product(ServerImage(name["digest"], name["source"]))
        reason = _why_it_tested_nothing(job) or _why_it_is_no_soak(run, job)
        if not is_of_image:
            if not reason:
                found.of_other_servers.append(_attempt(source, run, (job, int(name["part"]))))
        elif reason:
            facts = job["run_attempt"], int(name["part"]), job["conclusion"], reason
            found.not_counted.append(_not_counted(source, run, facts))
        else:
            found.attempts.append(_attempt(source, run, (job, int(name["part"]))))


def _executed(jobs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """When one job runs again, GitHub lists a copy of each other job for the new attempt, with its old start time."""
    first: dict[tuple[str, str | None], dict[str, Any]] = {}
    for job in sorted(jobs, key=lambda item: item["run_attempt"]):
        first.setdefault((job["name"], job["started_at"]), job)
    return list(first.values())


def _why_it_tested_nothing(job: dict[str, Any]) -> str:
    if job["status"] != "completed":
        return ""
    steps = _conclusions(job)
    if not steps and job["conclusion"] in ("cancelled", "skipped"):
        return "it ended before its first step"
    if (steps.get(INSTALL_STEP), steps.get(SOAK_STEP)) == ("skipped", "skipped"):
        failed = ", ".join(name for name, conclusion in steps.items() if conclusion not in ("success", "skipped"))
        return f"it ended before it began to create its install, at: {failed or 'no step'}"
    return ""


def _why_it_is_no_soak(run: dict[str, Any], job: dict[str, Any]) -> str:
    """A part that began its install counts under any title, so that no title can hide a soak that ran."""
    if not run["display_title"].endswith(DRY_RUN_TITLE) or _conclusions(job).get(INSTALL_STEP) not in (None, "skipped"):
        return ""
    return "it is part of a dry run, but GitHub does not show that it ended before its install"


def _conclusions(job: dict[str, Any]) -> dict[str, str | None]:
    return {step["name"]: step["conclusion"] for step in job.get("steps") or []}


def _not_counted(source: RunSource, run: dict[str, Any], facts: tuple[int, int | None, str | None, str]) -> NotCounted:
    attempt, part, conclusion, reason = facts
    record = source.read(f"repos/{source.repository}/actions/runs/{run['id']}/attempts/{attempt}")
    actor = (record.get("triggering_actor") or record["actor"])["login"]
    return NotCounted(run["id"], attempt, part, run["head_sha"], actor, conclusion or "none yet", reason)


def _attempt(source: RunSource, run: dict[str, Any], facts: tuple[dict[str, Any], int]) -> PartAttempt:
    job, part = facts
    name = PART_JOB_RE.fullmatch(job["name"])
    steps = _conclusions(job)
    failed = tuple(name for name, conclusion in steps.items()
                   if conclusion not in ("success", "skipped") and name not in VERDICT_STEPS)
    number = job["run_attempt"]
    return PartAttempt(
        run["id"], run["head_sha"], part, number, ServerImage(name["digest"], name["source"]),
        job["status"] == "completed", failed,
        read_report(source, run["id"], (f"{install_id(run['id'], part)}-{number}", "summary.json")))


def read_report(source: RunSource, run_id: int, wanted: tuple[str, str]) -> dict[str, Any] | None:
    """One file of an attempt's report. None when the attempt did not write it, or its report expired or was deleted."""
    token, file_name = wanted
    name = quote(f"live-failure-suite-{token}")
    found = source.read(f"repos/{source.repository}/actions/runs/{run_id}/artifacts?name={name}")["artifacts"]
    kept = [item for item in found if not item["expired"]]
    if not kept:
        return None
    content = source.download(f"repos/{source.repository}/actions/artifacts/{kept[0]['id']}/zip")
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return json.loads(archive.read(file_name)) if file_name in archive.namelist() else None
