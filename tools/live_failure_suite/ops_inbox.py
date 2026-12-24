"""Every ops-inbox entry the run has seen, and which of them a case has judged."""

from __future__ import annotations

import json
from typing import Any

from .assertions import ops_inbox_kinds_between
from .models import WATCHDOG_RECOVERED_TITLE, WATCHDOG_RULE
from .service_api import ServiceApi


class InboxLog:
    """Keeps each entry once seen, because the inbox drops an alarm's entry when the alarm recovers and shows
    only the latest stage of a watchdog incident."""

    def __init__(self, api: ServiceApi) -> None:
        self._api = api
        self._entries: dict[str, dict[str, Any]] = {}
        self._judged: set[str] = set()
        self._judged_incidents: set[str] = set()

    def read(self) -> None:
        for entry in self._api.findings():
            self._entries[json.dumps([entry.get(name) for name in ("id", "detectedAt", "title")])] = entry

    def entries_between(self, window: tuple[str, str]) -> list[dict[str, Any]]:
        return [entry for entry in self._entries.values()
                if not self._ends_a_judged_incident(entry) and ops_inbox_kinds_between([entry], window)]

    def kinds_between(self, window: tuple[str, str]) -> tuple[str, ...]:
        return ops_inbox_kinds_between(self.entries_between(window), window)

    def judge(self, window: tuple[str, str]) -> tuple[str, ...]:
        """The kinds a case answers for. An entry read later is not covered by its verdict, except the notice that a
        watchdog incident it did judge is over."""
        kinds = self.kinds_between(window)
        judged = {key: entry for key, entry in self._entries.items() if ops_inbox_kinds_between([entry], window)}
        self._judged |= judged.keys()
        self._judged_incidents |= {entry["id"] for entry in judged.values() if entry["rule"] == WATCHDOG_RULE}
        return kinds

    def unjudged_kinds(self, window: tuple[str, str]) -> tuple[str, ...]:
        return ops_inbox_kinds_between(
            [entry for key, entry in self._entries.items()
             if key not in self._judged and not self._ends_a_judged_incident(entry)], window)

    def _ends_a_judged_incident(self, entry: dict[str, Any]) -> bool:
        return (entry.get("rule") == WATCHDOG_RULE and entry.get("title") == WATCHDOG_RECOVERED_TITLE
                and entry.get("id") in self._judged_incidents)
