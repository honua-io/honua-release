"""Shared strict validation helpers for release-gate evaluators and verifiers."""
from __future__ import annotations

import datetime as dt
from typing import Any


def require_mapping(value: Any, path: str, error_type: type[ValueError] = ValueError) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise error_type(f"{path}: expected object")
    return value


def require_nonempty_str(value: Any, path: str, error_type: type[ValueError] = ValueError) -> str:
    if not isinstance(value, str) or not value.strip():
        raise error_type(f"{path}: expected nonempty string")
    return value.strip()


def parse_utc_timestamp(value: Any, path: str, error_type: type[ValueError] = ValueError) -> dt.datetime:
    raw = require_nonempty_str(value, path, error_type)
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise error_type(f"{path}: invalid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise error_type(f"{path}: timestamp must include timezone")
    return parsed.astimezone(dt.timezone.utc)
