"""Test support: which fields of a report move when one of its inputs changes."""
from __future__ import annotations

from typing import Any


def fields(report: Any, path: str = "") -> dict[str, Any]:
    """Every leaf of a report by its dotted path. A list is one field."""
    if not isinstance(report, dict):
        return {path: report}
    return {name: value for key, part in report.items()
            for name, value in fields(part, f"{path}.{key}" if path else key).items()}


def moved_fields(before: dict, after: dict) -> set[str]:
    old, new = fields(before), fields(after)
    return {name for name in old.keys() | new.keys() if name not in old or name not in new or old[name] != new[name]}
