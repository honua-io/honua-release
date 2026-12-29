"""Regression tests for tools/gate_validation.py."""
from __future__ import annotations

from datetime import timezone
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gate_validation import parse_utc_timestamp


def test_parse_utc_timestamp_accepts_z_and_offset():
    parsed = parse_utc_timestamp("2026-08-12T10:20:30Z", "ts")
    assert parsed.tzinfo == timezone.utc
    assert parsed.hour == 10
    parsed_offset = parse_utc_timestamp("2026-08-12T12:20:30+02:00", "ts")
    assert parsed_offset == parsed


def test_parse_utc_timestamp_rejects_embedded_z_and_naive():
    for bad in ("2026-08-12Z10:20:30Z", "2026-08-12T10:20:30", "2026-08-12Z10:20:30+00:00", "   ", 123):
        with pytest.raises(ValueError):
            parse_utc_timestamp(bad, "ts")
