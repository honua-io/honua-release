"""Every ops-inbox entry the run has seen, and which of them a case has judged."""

from __future__ import annotations

import json
from typing import Any, Iterable

from .assertions import inbox_kind, ops_inbox_kinds_between
from .case_rules import ONE_ENTRY_PER_FAULT_KINDS
from .models import WATCHDOG_RECOVERED_TITLE, WATCHDOG_RULE
from .service_api import ServiceApi, ServiceError
from .waiting import Deadline, StepTimeout

# Each task answers from its own memory, so one read may miss an entry that another task shows.
CONSECUTIVE_READS = 6
SOURCE_LIMIT_SECONDS = 120.0
RECORDED_FIELDS = ("rule", "severity", "title", "explanation", "subject", "detectedAt", "evidenceRefs")


Identity = tuple[Any, Any]


def _on_one_line(value: Any) -> Any:
    if isinstance(value, dict):
        return {name: _on_one_line(item) for name, item in value.items()}
    if isinstance(value, list):
        return [_on_one_line(item) for item in value]
    return " ".join(value.split()) if isinstance(value, str) else value


def inbox_record(entry: dict[str, Any]) -> dict[str, Any]:
    return {name: _on_one_line(entry.get(name)) for name in RECORDED_FIELDS}


def distinct_kinds(entries: Iterable[dict[str, Any]]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(map(inbox_kind, entries)))


def repeated_kinds(entries: list[dict[str, Any]]) -> dict[str, int]:
    """The kinds that told the operator of one fault more than once, and how often. Takes unredacted entries: redaction
    makes every id of the server the same."""
    ids = {kind: {entry["id"] for entry in entries if inbox_kind(entry) == kind} for kind in ONE_ENTRY_PER_FAULT_KINDS}
    return {kind: len(found) for kind, found in ids.items() if len(found) > 1}


def described(record: dict[str, Any]) -> str:
    return (f"{record['rule']} ({record['severity']}): {record['title']}: {record['explanation']} "
            f"[subject {json.dumps(record['subject'])}, detected {record['detectedAt']}]")


def _identity(entry: dict[str, Any]) -> Identity:
    """The server may date an open entry anew at each read, but keeps its id and, for the same news, its title."""
    return entry.get("id"), entry.get("title")


def distinct(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each entry once, as it was first seen."""
    found: dict[Identity, dict[str, Any]] = {}
    for entry in entries:
        found.setdefault(_identity(entry), entry)
    return list(found.values())


class InboxIncomplete(ServiceError):
    """The server answered, but could not read every source of its inbox."""


class InboxLog:
    """Keeps each entry once seen, because the inbox drops an alarm's entry when the alarm recovers and shows
    only the latest stage of a watchdog incident."""

    def __init__(self, api: ServiceApi) -> None:
        self._api = api
        self._entries: dict[str, dict[str, Any]] = {}
        self._judged: set[str] = set()
        self._judged_incidents: set[str] = set()
        # Every open entry as it was first seen, and how many complete reads in a row have missed it.
        self._open: dict[Identity, dict[str, Any]] = {}
        self._missed: dict[Identity, int] = {}
        self._empty_reads = 0
        # Open since before the first case; the run answers for these until they close.
        self._at_rest: set[Identity] = set()

    @property
    def stays_empty(self) -> bool:
        return self._empty_reads >= CONSECUTIVE_READS

    @property
    def has_open_entries(self) -> bool:
        return bool(self._open)

    @property
    def open_entries(self) -> list[dict[str, Any]]:
        return list(self._open.values())

    def has_open_rule(self, rule: str) -> bool:
        return any(entry.get("rule") == rule for entry in self._open.values())

    def read(self) -> None:
        """Keeps what the answer holds, also when the server says that a part is missing."""
        empty_reads, self._empty_reads = self._empty_reads, 0
        answer = self._api.findings()
        self._keep(answer.entries)
        if answer.unread_sources:
            raise InboxIncomplete(f"the ops inbox could not read {', '.join(answer.unread_sources)}")
        self._forget_closed({_identity(entry) for entry in answer.entries})
        self._empty_reads = 0 if answer.entries else empty_reads + 1

    def read_in_full(self, deadline: Deadline) -> None:
        """A read that a verdict rests on. A source the server cannot read at the moment gets time to come back."""
        problem = ""

        def is_complete() -> bool:
            nonlocal problem
            try:
                self.read()
            except InboxIncomplete as error:
                problem = str(error)
                return False
            return True

        try:
            deadline.wait_until(is_complete, (SOURCE_LIMIT_SECONDS, "every source of the ops inbox"))
        except StepTimeout as error:
            raise InboxIncomplete(f"{error}: {problem}") from error

    def _keep(self, entries: list[dict[str, Any]]) -> None:
        for entry in entries:
            identity = _identity(entry)
            self._open.setdefault(identity, entry)
            self._missed[identity] = 0
            if identity not in self._at_rest:
                self._entries[json.dumps([entry.get(name) for name in ("id", "detectedAt", "title")])] = entry

    def _forget_closed(self, answered: set[Identity]) -> None:
        for identity in self._open.keys() - answered:
            self._missed[identity] += 1
            if self._missed[identity] >= CONSECUTIVE_READS:
                del self._open[identity]
        self._at_rest &= self._open.keys()

    def report_at_rest(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The entries still open and those that have closed. The run answers for both, so no case is judged by them
        unless one that closed comes back."""
        closed = [entry for entry in distinct(self._entries.values()) if _identity(entry) not in self._open]
        self._at_rest = set(self._open)
        self._entries.clear()
        self._judged_incidents |= {entry["id"] for entry in self._open.values() if entry["rule"] == WATCHDOG_RULE}
        return list(self._open.values()), closed

    def entries_between(self, window: tuple[str, str]) -> list[dict[str, Any]]:
        return [entry for entry in self._entries.values()
                if not self._ends_a_judged_incident(entry) and ops_inbox_kinds_between([entry], window)]

    def kinds_between(self, window: tuple[str, str]) -> tuple[str, ...]:
        return ops_inbox_kinds_between(self.entries_between(window), window)

    def judge(self, window: tuple[str, str]) -> list[dict[str, Any]]:
        """The entries a case answers for. An entry read later is not covered by its verdict, except the notice that a
        watchdog incident it did judge is over."""
        entries = distinct(self.entries_between(window))
        judged = {key: entry for key, entry in self._entries.items() if ops_inbox_kinds_between([entry], window)}
        self._judged |= judged.keys()
        self._judged_incidents |= {entry["id"] for entry in judged.values() if entry["rule"] == WATCHDOG_RULE}
        return entries

    def unjudged_entries(self) -> list[dict[str, Any]]:
        """Whatever their date: one from before the run may reach the inbox only during it."""
        return distinct(entry for key, entry in self._entries.items()
                        if key not in self._judged and not self._ends_a_judged_incident(entry))

    def _ends_a_judged_incident(self, entry: dict[str, Any]) -> bool:
        return (entry.get("rule") == WATCHDOG_RULE and entry.get("title") == WATCHDOG_RECOVERED_TITLE
                and entry.get("id") in self._judged_incidents)
