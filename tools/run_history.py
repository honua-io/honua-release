"""What GitHub still knows about a workflow run beyond its latest conclusion: its earlier attempts and its jobs."""
from __future__ import annotations

from typing import Callable

import release_promise_v2 as promise

ReadJson = Callable[[str], dict]
INPUT_CHECKS = frozenset({"Use the immutable candidate inputs", "Refuse a lock its source commit does not derive"})
_JOB_PAGES = 60


def run_jobs(run_url: str, read: ReadJson) -> list[dict]:
    """Every job of every attempt of the run at this API address."""
    jobs: list[dict] = []
    for page in range(1, _JOB_PAGES + 1):
        answer = read(f"{run_url}/jobs?filter=all&per_page=50&page={page}")
        jobs += answer["jobs"]
        if len(jobs) >= answer["total_count"]:
            return jobs
        if not answer["jobs"]:
            break
    raise ValueError(f"{run_url} lists only {len(jobs)} of its jobs")


def _earlier_conclusions(run: dict, run_url: str, read: ReadJson) -> list[str | None]:
    """How each attempt before the latest one ended; a re-run replaces the run's own conclusion."""
    return [read(f"{run_url}/attempts/{attempt}").get("conclusion") for attempt in range(1, run.get("run_attempt") or 1)]


def _refused_its_inputs(job: dict) -> bool:
    return any(step.get("name") in INPUT_CHECKS and step.get("conclusion") == "failure" for step in job["steps"])


def _waited_in_vain(job: dict) -> bool:
    return job["steps"] == [] and job.get("conclusion") in ("cancelled", "skipped")


def never_began(run: dict, jobs: list[dict], reporting: tuple = ()) -> dict | None:
    """Who started a run that never began its work, and why it did not, or None when it may have begun.

    Only the steps GitHub recorded decide. `reporting` names the jobs that run whatever happened to the others."""
    working = [job for job in jobs if job.get("name") not in reporting]
    if run.get("conclusion") == "success" or any(not isinstance(job.get("steps"), list) for job in working):
        return None
    refused = [job for job in working if _refused_its_inputs(job)]
    if not all(_waited_in_vain(job) or job in refused for job in working):
        return None
    actor = run.get("triggering_actor") or run.get("actor") or {}
    return {"run": run["html_url"], "actor": actor.get("login"),
            "reason": "its inputs were refused" if refused else f"{run.get('conclusion')} before any step ran"}


def with_history(run: dict, run_url: str, read: ReadJson) -> dict:
    """The run with how its earlier attempts ended and, for a cancelled affected run, the jobs that failed in it.
    `Test Suite Summary` fails in every cancelled run, so it says nothing. GitHub calls a timed-out job cancelled;
    `CI Gate` fails then, and only then."""
    history = {"earlier_conclusions": _earlier_conclusions(run, run_url, read)}
    if promise.was_cancelled_as_affected(run):
        history["failed_jobs"] = [job["name"] for job in run_jobs(run_url, read) if job["name"] != "Test Suite Summary"
                                  and job.get("conclusion") not in ("success", "skipped", "cancelled")]
    return run | history
