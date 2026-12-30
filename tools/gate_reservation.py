#!/usr/bin/env python3
"""Keeps installs side by side, such as a soak's, and every other gate install out of each other's way in one account.

Each side reads the other's runs from GitHub, where a run shows from its dispatch on, before it creates anything. If
both start at once, at least one of them sees the other.
"""
from __future__ import annotations

import argparse
import os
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


def runs_under_way(workflow: str, read: Callable[[str], Any]) -> list[dict[str, Any]]:
    answer = read(f'repos/{REPOSITORY}/actions/workflows/{workflow}/runs?per_page={RECENT_RUNS}')
    return [run for run in answer['workflow_runs'] if run['status'] not in OVER_OR_BEHIND_ANOTHER]


def refuse_during_a_soak(read: Callable[[str], Any] = gh_json) -> None:
    runs = [str(run['id']) for run in runs_under_way(WORKFLOW, read) if has_the_account_for_itself(run['display_title'])]
    require(not runs, f"run {', '.join(runs)} has the account for itself; run again when it is over")


def has_the_account_for_itself(title: str) -> bool:
    return title.startswith(SOAK_TITLE) or title.endswith(SUITE_SIDE_BY_SIDE)


def part_stack_names(run_id: str) -> tuple[str, ...]:
    return tuple(GATE_PREFIX + install_id(run_id, part) for part in range(1, MOST_PARTS + 1))


def is_of_soak(stack_name: str, run_id: str) -> bool:
    """Also the nested stacks and the experiments of a part."""
    return any(stack_name == name or stack_name.startswith(f'{name}-') for name in part_stack_names(run_id))


def reserve_for_soak(run_id: str, aws: Callable[..., Any] = aws_json, read: Callable[[str], Any] = gh_json) -> None:
    """Installs side by side are safe only when none of them owns what the account has one of."""
    others = [f"{workflow} run {run['id']}" for workflow in INSTALLING_WORKFLOWS for run in runs_under_way(workflow, read)]
    others += sorted(name for name in live_gate_stack_names(aws) if not is_of_soak(name, run_id))
    require(not others, f"other gate installs are under way: {', '.join(others)}; run again when they are gone")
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
