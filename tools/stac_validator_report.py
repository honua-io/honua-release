#!/usr/bin/env python3
"""Turn the STAC API validator's printed output into the report check_conformance_evidence.py judges.

The validator exits 0 when it crashes and when it refuses to start, and after a refusal it still prints `Errors: none`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

NO_ERRORS = "Errors: none"
ERRORS_HEADING = "Errors:"
REFUSAL_PREFIX = "CRITICAL:"
QUOTED_LINES = 2


def validator_errors(output: str) -> list[str]:
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    refusals = [line for line in lines if line.startswith(REFUSAL_PREFIX)]
    if refusals:
        return refusals
    if lines and lines[-1] == NO_ERRORS:
        return []
    if ERRORS_HEADING in lines:
        found = [line[2:] for line in lines[lines.index(ERRORS_HEADING) + 1:] if line.startswith("- ")]
        if found:
            return found
    return [f"the validator stopped before its verdict: {' '.join(lines[:QUOTED_LINES]) or 'it printed nothing'}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for name in ("--validator-output", "--conformance", "--out"):
        parser.add_argument(name, type=Path, required=True)
    args = parser.parse_args(argv)
    declared = json.loads(args.conformance.read_text(encoding="utf-8")).get("conformsTo", [])
    errors = validator_errors(args.validator_output.read_text(encoding="utf-8"))
    args.out.write_text(json.dumps({"conformsTo": declared, "errors": errors}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
