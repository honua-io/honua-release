"""Connects a run to the test stack and the installed service."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import re
from typing import Any, Callable, Sequence

from .aws_calls import AwsCall, RecordedAws
from .case_session import Harness
from .cause_evidence import EvidenceSettings
from .gate_stack import GateStack, discover_installation
from .injectors import InjectionGuardError, TargetContext, verify_target_before_injection
from .installer_update import InstallerUpdateScript
from .models import CaseSpec
from .ops_inbox import InboxLog
from .probe_layer import ProbeLayer
from .service_api import ServiceApi
from .suite_runner import CLEAN_UP_RESERVE_SECONDS, SuiteRun, SuiteRunner
from .waiting import Clock, Deadline

CLIENT_TOKEN_RE = re.compile(r"^[a-z0-9-]{1,24}$")


@dataclass(frozen=True)
class LiveInputs:
    aws: AwsCall
    send: Callable[..., Any]
    api_key: str
    minutes: float
    installer_update: InstallerUpdateScript
    clock: Clock = Clock()
    evidence: EvidenceSettings = EvidenceSettings()


def connect(cases: Sequence[CaseSpec], context: TargetContext, inputs: LiveInputs) -> Harness:
    """What the cases work with, once the target has shown that every one of them may break it."""
    if not inputs.api_key:
        raise InjectionGuardError("the run needs an admin API key of the test install")
    if not CLIENT_TOKEN_RE.fullmatch(context.client_token):
        raise InjectionGuardError(f"the run token must match {CLIENT_TOKEN_RE.pattern}")
    aws = RecordedAws(inputs.aws, inputs.clock)
    for spec in cases:
        stack = verify_target_before_injection(aws, spec, context)
    installation = discover_installation(aws, stack)
    api = ServiceApi(installation.origin, inputs.api_key, inputs.send)
    layer = ProbeLayer(api, f"gate_probe_{context.client_token}".replace("-", "_"))
    deadline = Deadline.after(inputs.clock, inputs.minutes * 60 - CLEAN_UP_RESERVE_SECONDS)
    return Harness(aws, GateStack(aws, installation), api, layer, deadline, InboxLog(api),
                   inputs.installer_update, inputs.evidence)


def run_live(cases: Sequence[CaseSpec], context: TargetContext, inputs: LiveInputs) -> SuiteRun:
    """Run the cases; a run that cannot even connect is reported as a problem, never as an empty success."""
    harness = connect(cases, context, inputs)
    # A job's log is no terminal, so Python would keep these lines back until the run ends.
    return SuiteRunner(harness, context, partial(print, flush=True)).run(cases)
