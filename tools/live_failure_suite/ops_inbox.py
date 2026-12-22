"""Every ops-inbox entry the run has seen, and which of them a case has judged."""

from __future__ import annotations

import json
from typing import Any

from .assertions import ops_inbox_rules_between
from .service_api import ServiceApi


class InboxLog:
    """Keeps each entry once seen, because the inbox drops an alarm's entry when the alarm recovers."""

    def __init__(self, api: ServiceApi) -> None:
        self._api = api
        self._entries: dict[str, dict[str, Any]] = {}
        self._judged: set[str] = set()

    def read(self) -> None:
        for entry in self._api.findings():
            self._entries[json.dumps([entry.get("id"), entry.get("detectedAt")])] = entry

    def rules_between(self, window: tuple[str, str]) -> tuple[str, ...]:
        return ops_inbox_rules_between(list(self._entries.values()), window)

    def judge(self, window: tuple[str, str]) -> tuple[str, ...]:
        """The rules a case answers for; an entry read later is not covered by its verdict."""
        self._judged |= {key for key, entry in self._entries.items() if ops_inbox_rules_between([entry], window)}
        return self.rules_between(window)

    def unjudged_rules(self, window: tuple[str, str]) -> tuple[str, ...]:
        return ops_inbox_rules_between(
            [entry for key, entry in self._entries.items() if key not in self._judged], window)
