"""Reads every soak attempt of a candidate from GitHub, so that nobody chooses which ones count."""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import re
import subprocess
from typing import Any, Callable, Iterable
from urllib.parse import quote
import zipfile

WORKFLOW = "live-failure-suite.yml"
TRUNK = "trunk"
# The workflow's run-name for a soak. A run with a malformed campaign or part ends before it creates an install.
RUN_TITLE_RE = re.compile(r"Soak (?P<campaign>\S+), part (?P<part>\d+) of (?P<image>\S+)")
SOAK_STEP = "Soak the install in random faults"
# Red whenever the soak does not pass, which a single part never does.
VERDICT_STEPS = (SOAK_STEP, "Enforce fail-closed suite verdict")
INSTALL_STEP = "Create the install this run will break"
CAMPAIGN_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,39}")
PAGE_RUNS = 100


def require_campaign(name: str) -> None:
    if not CAMPAIGN_RE.fullmatch(name):
        raise ValueError("a soak needs the name of its campaign: 3 to 40 lowercase letters, digits and hyphens")


def digest_of(image: str) -> str:
    return image.rpartition("@")[2]


@dataclass(frozen=True)
class Candidate:
    """What a verdict is about. The commit is that of this repository, which holds the faults and the checks."""

    image: str
    commit: str


@dataclass(frozen=True)
class RunSource:
    repository: str
    read: Callable[[str], Any]
    download: Callable[[str], bytes]
    # The number of the run that asks; a deleted run before it leaves a gap. None outside the workflow.
    asking_run_number: int | None = None


@dataclass(frozen=True)
class PartAttempt:
    run_id: int
    attempt: int
    campaign: str
    part: int
    candidate: Candidate
    is_finished: bool
    # Steps that failed for another reason than the verdict of the soak.
    failed_steps: tuple[str, ...]
    summary: dict[str, Any] | None

    @property
    def token(self) -> str:
        return f"{self.run_id}-{self.attempt}"


@dataclass(frozen=True)
class CandidateRuns:
    attempts: tuple[PartAttempt, ...]
    # Of the same server image at another commit, which is another candidate.
    of_other_commits: tuple[PartAttempt, ...] = ()
    # Why runs may be missing here.
    gaps: tuple[str, ...] = ()


def gh_json(path: str) -> Any:
    return json.loads(gh_bytes(path))


def gh_bytes(path: str) -> bytes:
    return subprocess.run(["gh", "api", path], check=True, capture_output=True, stdin=subprocess.DEVNULL).stdout


def read_candidate(candidate: Candidate, source: RunSource) -> CandidateRuns:
    """Whatever the campaign was called. A branch cannot assume the role that injects faults, so only trunk counts."""
    runs, total = _every_run(source)
    attempts = [
        attempt for run in runs if run["head_branch"] == TRUNK
        and (title := RUN_TITLE_RE.fullmatch(run["display_title"]))
        and digest_of(title["image"]) == digest_of(candidate.image)
        for attempt in _attempts(source, run, title)]
    gaps = [f"GitHub counts {total} runs, but {len(runs)} were read"] if total != len(runs) else []
    if deleted := _deleted_runs(runs, candidate.commit, source.asking_run_number):
        gaps.append(f"runs are missing on GitHub, so their results are unknown: numbers {', '.join(map(str, deleted))}")
    return CandidateRuns(
        tuple(item for item in attempts if item.candidate.commit == candidate.commit),
        tuple(item for item in attempts if item.candidate.commit != candidate.commit), tuple(gaps))


def _every_run(source: RunSource) -> tuple[list[dict[str, Any]], int]:
    """Each run once, and how many there should be."""
    runs: dict[int, dict[str, Any]] = {}
    number = 0
    while True:
        number += 1
        page = source.read(f"repos/{source.repository}/actions/workflows/{WORKFLOW}/runs"
                           f"?per_page={PAGE_RUNS}&page={number}")
        runs.update((run["id"], run) for run in page["workflow_runs"])
        if len(page["workflow_runs"]) < PAGE_RUNS:
            return list(runs.values()), page["total_count"]


def _deleted_runs(runs: Iterable[dict[str, Any]], commit: str, asking: int | None) -> list[int]:
    """GitHub numbers the runs of a workflow without a gap. Runs older than the candidate say nothing about it."""
    commit_of = {run["run_number"]: run["head_sha"] for run in runs}
    own = [number for number, sha in commit_of.items() if sha == commit]
    if not own:
        return []
    before = max((number for number in commit_of if number < min(own)), default=0)
    newest = max(*commit_of, asking or 0)
    return [number for number in range(before + 1, newest) if number not in commit_of]


def _attempts(source: RunSource, run: dict[str, Any], title: re.Match[str]) -> list[PartAttempt]:
    found = []
    for number in range(1, run["run_attempt"] + 1):
        jobs = source.read(f"repos/{source.repository}/actions/runs/{run['id']}/attempts/{number}/jobs")["jobs"]
        if run["status"] == "completed" and _never_installed(jobs):
            continue
        failed = [step["name"] for job in jobs for step in job.get("steps") or []
                  if step["conclusion"] not in ("success", "skipped") and step["name"] not in VERDICT_STEPS]
        found.append(PartAttempt(
            run["id"], number, title["campaign"], int(title["part"]), Candidate(title["image"], run["head_sha"]),
            bool(jobs) and all(job["status"] == "completed" for job in jobs), tuple(failed),
            _summary(source, f"{run['id']}-{number}")))
    return found


def _never_installed(jobs: list[dict[str, Any]]) -> bool:
    """A run that was cancelled while it waited, or refused its inputs, has tested nothing."""
    steps = {step["name"]: step["conclusion"] for job in jobs for step in job.get("steps") or []}
    return all(job["status"] == "completed" for job in jobs) and (
        (not steps and all(job["conclusion"] in ("cancelled", "skipped") for job in jobs))
        or (steps.get(INSTALL_STEP), steps.get(SOAK_STEP)) == ("skipped", "skipped"))


def _summary(source: RunSource, token: str) -> dict[str, Any] | None:
    """None when the attempt ended before its soak, or its report has expired or was deleted."""
    run_id, name = token.split("-")[0], quote(f"live-failure-suite-{token}")
    found = source.read(f"repos/{source.repository}/actions/runs/{run_id}/artifacts?name={name}")["artifacts"]
    kept = [item for item in found if not item["expired"]]
    if not kept:
        return None
    content = source.download(f"repos/{source.repository}/actions/artifacts/{kept[0]['id']}/zip")
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return json.loads(archive.read("summary.json")) if "summary.json" in archive.namelist() else None
