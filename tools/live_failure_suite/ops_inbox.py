"""Every ops-inbox entry the run has seen, and which of them a case has judged."""

from __future__ import annotations

import json
from typing import Any, Iterable

from .assertions import inbox_kind, ops_inbox_kinds_between
from .models import WATCHDOG_RECOVERED_TITLE, WATCHDOG_RULE
from .service_api import ServiceApi

RECORDED_FIELDS = ("rule", "severity", "title", "explanation", "subject", "detectedAt", "evidenceRefs")


def inbox_record(entry: dict[str, Any]) -> dict[str, Any]:
    return {name: entry.get(name) for name in RECORDED_FIELDS}


def distinct_kinds(entries: Iterable[dict[str, Any]]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(map(inbox_kind, entries)))


def described(record: dict[str, Any]) -> str:
    return (f"{record['rule']} ({record['severity']}): {record['title']}: {record['explanation']} "
            f"[subject {json.dumps(record['subject'])}, detected {record['detectedAt']}]")


def _identity(entry: dict[str, Any]) -> tuple[Any, Any]:
    """The server may date an open entry anew at each read, but keeps its id and, for the same news, its title."""
    return entry.get("id"), entry.get("title")


def distinct(entries: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each entry once, as it was first seen."""
    found: dict[tuple[Any, Any], dict[str, Any]] = {}
    for entry in entries:
        found.setdefault(_identity(entry), entry)
    return list(found.values())


class InboxLog:
    """Keeps each entry once seen, because the inbox drops an alarm's entry when the alarm recovers and shows
    only the latest stage of a watchdog incident."""

    def __init__(self, api: ServiceApi) -> None:
        self._api = api
        self._entries: dict[str, dict[str, Any]] = {}
        self._judged: set[str] = set()
        self._judged_incidents: set[str] = set()
        # Open since before the first case; the run answers for these until they close.
        self._at_rest: set[tuple[Any, Any]] = set()

    def read(self) -> list[dict[str, Any]]:
        """The open entries. One that was reported at rest is not kept again for a case."""
        found = self._api.findings()
        self._at_rest &= {_identity(entry) for entry in found}
        for entry in found:
            if _identity(entry) in self._at_rest:
                continue
            self._entries[json.dumps([entry.get(name) for name in ("id", "detectedAt", "title")])] = entry
        return found

    def report_at_rest(self, entries: list[dict[str, Any]]) -> None:
        self._at_rest = {_identity(entry) for entry in entries}
        self._judged_incidents |= {entry["id"] for entry in entries if entry["rule"] == WATCHDOG_RULE}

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

    def unjudged_entries(self, window: tuple[str, str]) -> list[dict[str, Any]]:
        return distinct(entry for key, entry in self._entries.items()
                        if key not in self._judged and not self._ends_a_judged_incident(entry)
                        and ops_inbox_kinds_between([entry], window))

    def _ends_a_judged_incident(self, entry: dict[str, Any]) -> bool:
        return (entry.get("rule") == WATCHDOG_RULE and entry.get("title") == WATCHDOG_RECOVERED_TITLE
                and entry.get("id") in self._judged_incidents)
