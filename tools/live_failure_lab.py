"""The in-memory install the live failure suite runs against in its tests."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

import pytest

from launch_stack_aws import AwsCommandError
from tools.live_failure_fake_service import OPERATOR_KEY, USUAL_IMPORT_ROWS, FakeService
from tools.live_failure_fakes import BAD_IMAGE, GOOD_IMAGE, REGION, STACK_NAME, FakeAws, World
from tools.live_failure_installer_fake import TEMPLATE_URL, FakeInstallerScript
from tools.live_failure_suite import StackVariant, evaluate_suite, render_summary_markdown, resolve_cases, worker_job
from tools.live_failure_suite import fault_agent, hard_kill
from tools.live_failure_suite.cause_catalogue import CAUSE_EVIDENCE, issues_behind
from tools.live_failure_suite.cases import CASES
from tools.live_failure_suite.cause_evidence import EvidenceSettings, IssueStates
from tools.live_failure_suite.injectors import TargetContext
from tools.live_failure_suite.installer_update import InstallerUpdateScript
from tools.live_failure_suite.live import LiveInputs, run_live
from tools.live_failure_suite.models import SuiteSummary
from tools.live_failure_suite.suite_runner import SuiteRun

HA = StackVariant.HIGH_AVAILABILITY
STANDARD = StackVariant.STANDARD
HARD_KILL = StackVariant.HARD_KILL
RECORDED = {"image": fault_agent.AGENT_IMAGE, "pulledFrom": "public.ecr.aws", "serverSecrets": ["HONUA_ADMIN_PASSWORD"],
            "secretFromOutsideTheStack": fault_agent.OUTSIDE_SECRET,
            "differencesFromCustomer": {text: ["ServerTask"] for text in fault_agent.MEANING_OF_DIFFERENCE}}


@dataclass
class Lab:
    world: World
    aws: FakeAws
    service: FakeService
    minutes: float = 600
    closed_issues: set[str] = field(default_factory=set)
    evidence_dir: Path | None = None
    script: FakeInstallerScript = field(init=False)
    last_run: SuiteRun = field(init=False)
    fault_agent: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        self.script = FakeInstallerScript(self.aws)

    def run(self, *case_ids: str) -> SuiteSummary:
        cases = resolve_cases("custom", ",".join(case_ids))
        context = TargetContext(
            stack_name=STACK_NAME, region=REGION, stack_variant=self.world.variant,
            good_image_uri=GOOD_IMAGE, bad_image_uri=BAD_IMAGE, client_token="run-1", fault_agent=self.fault_agent)
        run = run_live(cases, context, LiveInputs(
            aws=self.aws, send=self.service.send, api_key=OPERATOR_KEY, minutes=self.minutes,
            clock=self.world.time.clock(), evidence=EvidenceSettings(self._issues(), self.evidence_dir),
            installer_update=InstallerUpdateScript(Path("harness"), REGION, TEMPLATE_URL, self.script)))
        self.last_run = run
        return evaluate_suite(cases, run.observations, run.problems)

    def _issues(self) -> IssueStates:
        return IssueStates({reference: "closed" if reference in self.closed_issues else "open"
                            for reference in issues_behind(list(CAUSE_EVIDENCE))})


def lab(variant: StackVariant = STANDARD) -> Lab:
    world = World(variant=variant)
    return Lab(world, FakeAws(world), FakeService(world), fault_agent=RECORDED if variant is HARD_KILL else None)


def evidence_of(subject: Lab, case_id: str) -> dict[str, dict]:
    """The case's evidence by what it shows, from the summary that a reader gets."""
    summary = subject.run(case_id)
    [result] = json.loads(json.dumps(summary.to_dict()))["cases"]
    [judged] = [item["measured"] for item in result["assertions"] if item["name"] == "cause_evidence"]
    assert all(item["shows"] in render_summary_markdown(summary) for item in judged)
    return {item["shows"]: item for item in judged}


def variant_of(case_id: str) -> Lab:
    return lab(CASES[case_id].required_stack_variant or STANDARD)


def refuse(service: str, operation: str, code: str):
    def refused(*_command):
        raise AwsCommandError(f"aws {service} {operation} failed ({code})", code)
    return refused


def refuse_the_log(subject: Lab) -> None:
    subject.aws.overrides["logs", "filter-log-events"] = refuse("logs", "filter-log-events", "AccessDeniedException")


def shown(case_id: str) -> list[dict[str, Any]]:
    """Recorded cause evidence of a case that shows everything it must."""
    return [{"shows": item.shows, "source": item.source.value, "status": "found", "providedBy": list(item.provided_by),
             "openIssues": [], "held": ""} for item in CAUSE_EVIDENCE[case_id]]


def red(summary: SuiteSummary, expected: str) -> None:
    said = "; ".join([*summary.reasons, *(item.error for item in summary.results)])
    assert (summary.overall, summary.exit_code) == ("fail", 1)
    assert expected in said, said


def outage(subject: Lab, starts: float, seconds: float) -> None:
    subject.world.time.after(starts, lambda: setattr(subject.world, "reachable", False))
    subject.world.time.after(starts + seconds, lambda: setattr(subject.world, "reachable", True))


@pytest.fixture(autouse=True)
def small_import(monkeypatch):
    monkeypatch.setattr(worker_job, "JOB_ROWS", USUAL_IMPORT_ROWS)
    monkeypatch.setattr(hard_kill, "KILL_JOB_ROWS", USUAL_IMPORT_ROWS)
