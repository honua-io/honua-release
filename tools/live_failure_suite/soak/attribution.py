"""Who has to answer for a red reason. What nobody can tell is the image's, because the image is what ships."""

from __future__ import annotations

from enum import Enum
from typing import Sequence

from ..evaluator import CAUSE_EVIDENCE_ASSERTION
from ..models import CaseResult
from .rig_evidence import RigEvidence

UNEXPLAINED_ALARM = "an alarm this fault does not explain: "
LOAD_STOOD_STILL = "the load stood still"
NO_TIME_LEFT = "no time was left"
INBOX_ENTRIES = "ops-inbox entries "
# Assertions that compare the product with a list or a wording in this repository, which may be the part that is wrong.
JUDGED_BY_THE_SOAK = frozenset({
    "ops_inbox_entry", "told_in_plain_words", "no_operator_action", CAUSE_EVIDENCE_ASSERTION})


class Origin(str, Enum):
    # A refused AWS call explains it word for word.
    RIG = "rig"
    # A correction of the soak's own code could make it green.
    SOAK = "soak"
    IMAGE = "image"


def origin_of_case(result: CaseResult | None, problems: Sequence[str], evidence: RigEvidence) -> Origin:
    if result is None:
        return Origin.SOAK
    if not problems and evidence.explains_case(result):
        return Origin.RIG
    failed = {item.name for item in result.assertions if item.executed and not item.passed}
    is_measured = result.recovery_seconds is not None and not result.missing_assertions
    is_soaks = is_measured and failed <= JUDGED_BY_THE_SOAK and all(
        item.startswith((UNEXPLAINED_ALARM, LOAD_STOOD_STILL)) for item in problems)
    return Origin.SOAK if is_soaks else Origin.IMAGE


def origin_of_problem(text: str, evidence: RigEvidence) -> Origin:
    if evidence.explains(text):
        return Origin.RIG
    return Origin.SOAK if text.startswith((INBOX_ENTRIES, NO_TIME_LEFT)) else Origin.IMAGE
