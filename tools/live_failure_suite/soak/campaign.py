"""Reads every attempt of every run of a soak campaign from GitHub, so that nobody chooses which ones count."""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import re
import subprocess
from typing import Any, Callable
from urllib.parse import quote
import zipfile

WORKFLOW = "live-failure-suite.yml"
# The workflow's run-name for a soak.
RUN_TITLE_RE = re.compile(r"Soak (?P<campaign>\S+), part (?P<part>\d+)")
# Red whenever the soak does not pass, which a single part never does.
VERDICT_STEPS = ("Soak the install in random faults", "Enforce fail-closed suite verdict")
DELETION_STEP = "Delete the install and prove nothing billable is left"
CAMPAIGN_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,39}")
PAGE_RUNS = 100


def require_campaign(name: str) -> None:
    if not CAMPAIGN_RE.fullmatch(name):
        raise ValueError("a soak needs the name of its campaign: 3 to 40 lowercase letters, digits and hyphens")


@dataclass(frozen=True)
class RunSource:
    repository: str
    read: Callable[[str], Any]
    download: Callable[[str], bytes]


@dataclass(frozen=True)
class PartAttempt:
    run_id: int
    attempt: int
    part: int
    is_finished: bool
    # Steps that failed for another reason than the verdict of the soak.
    failed_steps: tuple[str, ...]
    summary: dict[str, Any] | None

    @property
    def token(self) -> str:
        return f"{self.run_id}-{self.attempt}"


def gh_json(path: str) -> Any:
    return json.loads(gh_bytes(path))


def gh_bytes(path: str) -> bytes:
    return subprocess.run(["gh", "api", path], check=True, capture_output=True, stdin=subprocess.DEVNULL).stdout


def read_campaign(campaign: str, source: RunSource) -> tuple[list[PartAttempt], list[str]]:
    """The attempts of the campaign, and the other campaigns that ran on the same commits."""
    titled = [(run, found) for run in _every_run(source) if (found := RUN_TITLE_RE.fullmatch(run["display_title"]))]
    own = [(run, int(found["part"])) for run, found in titled if found["campaign"] == campaign]
    commits = {run["head_sha"] for run, _ in own}
    others = {found["campaign"] for run, found in titled if run["head_sha"] in commits} - {campaign}
    attempts = [_attempt(source, run, (number, part)) for run, part in own
                for number in range(1, run["run_attempt"] + 1)]
    return attempts, sorted(others)


def _every_run(source: RunSource) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    while True:
        page = source.read(f"repos/{source.repository}/actions/workflows/{WORKFLOW}/runs"
                           f"?per_page={PAGE_RUNS}&page={len(runs) // PAGE_RUNS + 1}")["workflow_runs"]
        runs += page
        if len(page) < PAGE_RUNS:
            return runs


def _attempt(source: RunSource, run: dict[str, Any], numbers: tuple[int, int]) -> PartAttempt:
    number, part = numbers
    jobs = source.read(f"repos/{source.repository}/actions/runs/{run['id']}/attempts/{number}/jobs")["jobs"]
    failed = [step["name"] for job in jobs for step in job.get("steps") or []
              if step["conclusion"] not in ("success", "skipped") and step["name"] not in VERDICT_STEPS]
    return PartAttempt(
        run["id"], number, part, bool(jobs) and all(job["status"] == "completed" for job in jobs), tuple(failed),
        _summary(source, f"{run['id']}-{number}"))


def _summary(source: RunSource, token: str) -> dict[str, Any] | None:
    """None when the attempt ended before its soak, or its report is no longer kept."""
    run_id, name = token.split("-")[0], quote(f"live-failure-suite-{token}")
    found = source.read(f"repos/{source.repository}/actions/runs/{run_id}/artifacts?name={name}")["artifacts"]
    kept = [item for item in found if not item["expired"]]
    if not kept:
        return None
    content = source.download(f"repos/{source.repository}/actions/artifacts/{kept[0]['id']}/zip")
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return json.loads(archive.read("summary.json")) if "summary.json" in archive.namelist() else None
