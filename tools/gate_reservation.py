#!/usr/bin/env python3
"""Keeps installs side by side, such as a soak's, and every other gate install out of each other's way in one account.

Each side reads the other's runs from GitHub, where a run shows from its dispatch on, before it creates anything. If
both start at once, at least one of them sees the other.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from typing import Any, Callable, Sequence

from gate_stack_session import aws_json
from gate_stacks import GATE_PREFIX, live_gate_stack_names
from launch_stack_observations import ObservationError, require
from live_failure_suite.assertions import redact_value
from live_failure_suite.soak.candidate_runs import SOAK_TITLE, WORKFLOW, gh_json, install_id

REPOSITORY = 'honua-io/honua-release'
# Whatever creates a gate install, less the suite, whose runs wait for each other.
INSTALLING_WORKFLOWS = (
    'release-gates.yml', 'candidate-round.yml', 'produce-launch-stack-proof.yml', 'produce-runs-itself-proof.yml',
    'produce-cfn-upgrade-dr-proof.yml')
RECENT_RUNS = 100
SUITE_SIDE_BY_SIDE = ', side by side'
# A run that is pending waits for another one of its own workflow and makes its own check after that.
OVER_OR_BEHIND_ANOTHER = ('completed', 'pending')
MOST_PARTS = 99
# The job of a part of a soak, or of a group of cases.
INSTALL_JOB_RE = re.compile(r'(?:soak part|install) (\d+) of \d+')
DELETION_STEP = 'Delete the install and prove nothing billable is left'


def runs_under_way(workflow: str, read: Callable[[str], Any]) -> list[dict[str, Any]]:
    answer = read(f'repos/{REPOSITORY}/actions/workflows/{workflow}/runs?per_page={RECENT_RUNS}')
    return [run for run in answer['workflow_runs'] if run['status'] not in OVER_OR_BEHIND_ANOTHER]


def refuse_during_a_soak(read: Callable[[str], Any] = gh_json) -> None:
    runs = [str(run['id']) for run in runs_under_way(WORKFLOW, read) if has_the_account_for_itself(run['display_title'])]
    require(not runs, f"run {', '.join(runs)} has the account for itself; run again when it is over")


def has_the_account_for_itself(title: str) -> bool:
    return title.startswith(SOAK_TITLE) or title.endswith(SUITE_SIDE_BY_SIDE)


def is_of_part(stack_name: str, run_id: str, part: int) -> bool:
    """Also the nested stacks and the experiments of a part."""
    name = GATE_PREFIX + install_id(run_id, part)
    return stack_name == name or stack_name.startswith(f'{name}-')


def is_of_soak(stack_name: str, run_id: str) -> bool:
    return any(is_of_part(stack_name, run_id, part) for part in range(1, MOST_PARTS + 1))


def install_jobs(run_id: str, read: Callable[[str], Any]) -> dict[int, dict[str, Any]]:
    """The newest job of each install of a run."""
    jobs = read(f'repos/{REPOSITORY}/actions/runs/{run_id}/jobs?per_page={RECENT_RUNS}')['jobs']
    return {int(found[1]): job for job in jobs if (found := INSTALL_JOB_RE.search(job['name']))}


def failed_to_delete(job: dict[str, Any]) -> bool:
    return any(step['name'] == DELETION_STEP and step['conclusion'] == 'failure' for step in job.get('steps') or [])


def require_finished_installs_gone(run_id: str, stacks: set[str], jobs: dict[int, dict[str, Any]]) -> None:
    """What an install leaves behind still uses the account's limits, so none starts beside it. The status of a stack
    does not tell: a teardown under way repeats a deletion that failed."""
    at_work = [part for part, job in jobs.items() if job['status'] == 'in_progress']
    left = sorted(name for name in stacks if not any(is_of_part(name, run_id, part) for part in at_work))
    left += [f"what the teardown report of '{job['name']}' names" for job in jobs.values() if failed_to_delete(job)]
    require(not left, f"an install of this run was not deleted, so no other one starts. Left: {', '.join(left)}")


def reserve_for_soak(run_id: str, aws: Callable[..., Any] = aws_json, read: Callable[[str], Any] = gh_json) -> None:
    """Installs side by side are safe only when none of them owns what the account has one of."""
    others = [f"{workflow} run {run['id']}" for workflow in INSTALLING_WORKFLOWS for run in runs_under_way(workflow, read)]
    # The jobs are read first: a job that ends in between has a stack here only if it left one.
    jobs, stacks = install_jobs(run_id, read), live_gate_stack_names(aws)
    own = {name for name in stacks if is_of_soak(name, run_id)}
    others += sorted(stacks - own)
    require(not others, f"other gate installs are under way: {', '.join(others)}; run again when they are gone")
    require_finished_installs_gone(run_id, own, jobs)
    require(bool(aws('guardduty', 'list-detectors')['DetectorIds']),
            'the account has no threat detector, so the first install would own the one that the others use')
    require(bool(aws('configservice', 'describe-configuration-recorders')['ConfigurationRecorders']),
            'the account has no configuration recorder, so the first install would own the one that the others use')


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('refuse-during-a-soak', 'reserve-for-soak'))
    command = parser.parse_args(argv).command
    try:
        if command == 'reserve-for-soak':
            reserve_for_soak(os.environ['GITHUB_RUN_ID'])
        else:
            refuse_during_a_soak()
    except (ObservationError, RuntimeError, OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        print(f'::error::{command}: {redact_value(str(error))}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
