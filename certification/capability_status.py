"""Shared non-GA capability status rules sourced from certification/ga-capabilities.v1.json."""

from __future__ import annotations

from collections.abc import Iterable
from functools import lru_cache
import json
from pathlib import Path

LEDGER = Path(__file__).resolve().parent / "ga-capabilities.v1.json"


@lru_cache(maxsize=4)
def load_non_ga_statuses(ledger_path: Path = LEDGER) -> frozenset[str]:
    data = json.loads(ledger_path.read_text(encoding="utf-8"))
    statuses = data.get("nonGaStatuses")
    if not isinstance(statuses, list) or not all(isinstance(s, str) and s.strip() for s in statuses):
        raise ValueError(f"{ledger_path.name} nonGaStatuses must be a list of non-empty strings")
    return frozenset(s.strip().lower() for s in statuses)


def non_ga_status(entry: dict | None, statuses: Iterable[str] | None = None) -> str | None:
    if not isinstance(entry, dict):
        return None
    status = entry.get("status")
    if not isinstance(status, str):
        return None
    normalized = status.strip().lower()
    excluded = (
        load_non_ga_statuses()
        if statuses is None
        else frozenset(s.strip().lower() for s in statuses if isinstance(s, str))
    )
    return normalized if normalized in excluded else None


def capability_is_implemented(capability: dict | None, statuses: Iterable[str] | None = None) -> bool:
    if not isinstance(capability, dict):
        return False
    if non_ga_status(capability, statuses) is not None:
        return False
    return bool((capability.get("maturity") or {}).get("implemented"))
