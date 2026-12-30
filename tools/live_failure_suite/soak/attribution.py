"""Who has to answer for a red reason. What nobody can tell is the image's, because the image is what ships.

An alarm, an inbox entry or a wording the soak did not expect is a finding about the product. If the soak's catalogue is
what has to change, the next soak is another one, and it does not take the old finding away.
"""

from __future__ import annotations

from enum import Enum
from typing import Sequence

from ..models import CaseResult
from .rig_evidence import RigEvidence

# It counts only what the suite itself changed on AWS, which no product can cause.
OWN_ACTIONS_CHECK = "no_operator_action"
# The code that changes AWS in a case, notes each change and judges the count.
OWN_ACTIONS_CODE = tuple(f"tools/live_failure_suite/{name}.py" for name in (
    "aws_calls", "case_session", "evaluator", "procedures", "soak/procedures"))


class Origin(str, Enum):
    # A refused AWS call explains it word for word.
    RIG = "rig"
    # The record itself shows that the soak did it.
    SOAK = "soak"
    IMAGE = "image"


def origin_of_case(result: CaseResult | None, problems: Sequence[str], evidence: RigEvidence) -> Origin:
    if result is None or problems:
        return Origin.IMAGE
    if evidence.explains_case(result):
        return Origin.RIG
    failed = [item.name for item in result.assertions if not item.passed]
    is_measured = result.recovery_seconds is not None and not result.missing_assertions
    return Origin.SOAK if is_measured and failed == [OWN_ACTIONS_CHECK] else Origin.IMAGE


def origin_of_problem(text: str, evidence: RigEvidence) -> Origin:
    return Origin.RIG if evidence.explains(text) else Origin.IMAGE
