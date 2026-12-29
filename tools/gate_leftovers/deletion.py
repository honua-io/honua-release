"""Delete mode: only what is on the approved list, one kind per run, each item judged again just before it goes."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import time
from typing import Any

from gate_leftovers.account import READ_ERRORS, Account, describe_error
from gate_leftovers.kinds import KINDS, Leftover, describe
from gate_leftovers.records import Candidate
from gate_leftovers.rules import UNREADABLE_REASON, Judge, Kept, Protected

STARTED, DELETED, FAILED, REFUSED = 'started', 'deleted', 'failed', 'refused'
GONE, SCHEDULED, NOT_REACHED = 'already gone', 'already scheduled', 'not reached'
# A chained role session ends after one hour; nothing new starts close to that.
START_BUDGET_SECONDS = 45 * 60


@dataclass(frozen=True)
class Outcome:
    item: Candidate
    result: str
    detail: str = ''


@dataclass(frozen=True)
class Order:
    resource_type: str
    limit: int


class Remover:
    def __init__(self, aws: Any, protected: Protected, record: Callable[[list[Outcome]], None]) -> None:
        self._aws = aws
        self._protected = protected
        # Called with every outcome so far, before and after each deletion: an interrupted run leaves its trace.
        self._record = record
        self._outcomes: list[Outcome] = []
        self._history: dict[str, list[dict]] = {}

    def run(self, approved: Sequence[Candidate], order: Order) -> list[Outcome]:
        """Work through the approved items of one kind until the limit of attempted deletions is reached."""
        started = time.monotonic()
        for item in (item for item in approved if item.resource_type == order.resource_type):
            attempts = sum(outcome.result in (DELETED, FAILED) for outcome in self._outcomes)
            if attempts >= order.limit or time.monotonic() - started > START_BUDGET_SECONDS:
                self._note(Outcome(item, NOT_REACHED))
            else:
                self._note(self._remove(item))
        return self._outcomes

    def _note(self, outcome: Outcome) -> None:
        if self._outcomes and self._outcomes[-1].result == STARTED:
            self._outcomes.pop()
        self._outcomes.append(outcome)
        self._record(self._outcomes)

    def _remove(self, item: Candidate) -> Outcome:
        account = Account(self._aws, self._history)
        listed = Leftover(item.resource_type, item.identifier, (), item.container)
        try:
            details = describe(account, listed)
            if details is None or details.scheduled:
                return Outcome(item, SCHEDULED if details else GONE)
            leftover = next((found for found in KINDS[item.resource_type].find(account)
                             if (found.identifier, found.container) == (item.identifier, item.container)), listed)
        except READ_ERRORS as error:
            return Outcome(item, REFUSED, f'{UNREADABLE_REASON}: {describe_error(error)}')
        verdict = Judge(account, self._protected).judge(leftover)
        if verdict is None:
            return Outcome(item, GONE)
        if isinstance(verdict, Kept):
            return Outcome(item, REFUSED, f'{verdict.reason} {verdict.detail}'.strip())
        if not verdict.same_resource(item):
            return Outcome(item, REFUSED, 'it changed after the list was made')
        return self._delete(item, leftover)

    def _delete(self, item: Candidate, leftover: Leftover) -> Outcome:
        self._note(Outcome(item, STARTED))
        try:
            KINDS[item.resource_type].delete(self._aws, leftover)
        except READ_ERRORS as error:
            return Outcome(item, FAILED, str(error))
        return Outcome(item, DELETED)
