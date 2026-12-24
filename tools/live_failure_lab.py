"""The in-memory install the live failure suite runs against in its tests."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from tools.live_failure_fake_service import OPERATOR_KEY, SYNCHRONOUS_PUBLISH_ROWS, FakeService
from tools.live_failure_fakes import BAD_IMAGE, GOOD_IMAGE, STACK_NAME, FakeAws, World
from tools.live_failure_suite import StackVariant, evaluate_suite, resolve_cases, worker_job
from tools.live_failure_suite.injectors import TargetContext
from tools.live_failure_suite.live import LiveInputs, run_live
from tools.live_failure_suite.models import SuiteSummary

HA = StackVariant.HIGH_AVAILABILITY
STANDARD = StackVariant.STANDARD


@dataclass
class Lab:
    world: World
    aws: FakeAws
    service: FakeService
    minutes: float = 600

    def run(self, *case_ids: str) -> SuiteSummary:
        cases = resolve_cases("custom", ",".join(case_ids))
        context = TargetContext(
            stack_name=STACK_NAME, region="us-east-1", stack_variant=self.world.variant,
            good_image_uri=GOOD_IMAGE, bad_image_uri=BAD_IMAGE, client_token="run-1")
        run = run_live(cases, context, LiveInputs(
            aws=self.aws, send=self.service.send, api_key=OPERATOR_KEY, minutes=self.minutes,
            clock=self.world.time.clock()))
        return evaluate_suite(cases, run.observations, run.problems)


def lab(variant: StackVariant = STANDARD) -> Lab:
    world = World(variant=variant)
    return Lab(world, FakeAws(world), FakeService(world))


def red(summary: SuiteSummary, expected: str) -> None:
    said = "; ".join([*summary.reasons, *(item.error for item in summary.results)])
    assert (summary.overall, summary.exit_code) == ("fail", 1)
    assert expected in said, said


def outage(subject: Lab, starts: float, seconds: float) -> None:
    subject.world.time.after(starts, lambda: setattr(subject.world, "reachable", False))
    subject.world.time.after(starts + seconds, lambda: setattr(subject.world, "reachable", True))


@pytest.fixture(autouse=True)
def small_import(monkeypatch):
    monkeypatch.setattr(worker_job, "JOB_ROWS", SYNCHRONOUS_PUBLISH_ROWS + 1)
