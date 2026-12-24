"""Delete mode: only what is on the approved list, one kind per run, each item judged again just before it goes."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import time
from typing import Any

from gate_leftovers.account import READ_ERRORS, Account, describe_error
from gate_leftovers.kinds import KINDS, Leftover
from gate_leftovers.records import Candidate
from gate_leftovers.rules import UNREADABLE_REASON, Judge, Kept, Protected

DELETED, GONE, REFUSED, FAILED, NOT_REACHED = 'deleted', 'already gone', 'refused', 'failed', 'not reached'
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
    def __init__(self, aws: Any, protected: Protected, monotonic: Callable[[], float] = time.monotonic) -> None:
        self._aws = aws
        self._protected = protected
        self._monotonic = monotonic
        self._history: dict[str, list[dict]] = {}

    def run(self, approved: Sequence[Candidate], order: Order) -> list[Outcome]:
        """Work through the approved items of one kind until the limit of attempted deletions is reached."""
        started = self._monotonic()
        outcomes: list[Outcome] = []
        for item in (item for item in approved if item.resource_type == order.resource_type):
            attempts = sum(outcome.result in (DELETED, FAILED) for outcome in outcomes)
            if attempts >= order.limit or self._monotonic() - started > START_BUDGET_SECONDS:
                outcomes.append(Outcome(item, NOT_REACHED))
            else:
                outcomes.append(self._remove(item))
        return outcomes

    def _remove(self, item: Candidate) -> Outcome:
        account = Account(self._aws, self._history)
        try:
            leftover = self._found(account, item)
        except READ_ERRORS as error:
            return Outcome(item, REFUSED, f'{UNREADABLE_REASON}: {describe_error(error)}')
        if leftover is None:
            return Outcome(item, GONE)
        verdict = Judge(account, self._protected).judge(leftover)
        if verdict is None:
            return Outcome(item, GONE)
        if isinstance(verdict, Kept):
            return Outcome(item, REFUSED, f'{verdict.reason} {verdict.detail}'.strip())
        if not verdict.same_resource(item):
            return Outcome(item, REFUSED, 'it changed after the list was made')
        return self._delete(item, leftover)

    def _found(self, account: Account, item: Candidate) -> Leftover | None:
        return next((leftover for leftover in KINDS[item.resource_type].find(account)
                     if (leftover.identifier, leftover.container) == (item.identifier, item.container)), None)

    def _delete(self, item: Candidate, leftover: Leftover) -> Outcome:
        try:
            KINDS[item.resource_type].delete(self._aws, leftover)
        except READ_ERRORS as error:
            return Outcome(item, FAILED, str(error))
        return Outcome(item, DELETED)
