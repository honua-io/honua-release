"""Shared strict validation helpers for release-gate evaluators and verifiers."""
from __future__ import annotations

import datetime as dt
import re
from typing import Any

_ISO_UTC_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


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
    if not _ISO_UTC_RE.fullmatch(raw):
        raise error_type(f"{path}: invalid ISO-8601 timestamp")
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError as exc:
        raise error_type(f"{path}: invalid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise error_type(f"{path}: timestamp must include timezone")
    return parsed.astimezone(dt.timezone.utc)
