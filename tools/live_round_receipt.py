#!/usr/bin/env python3
"""Live-round results from the suite's JUnit report, and the live-regression receipt for one candidate.

Every case for a live finding must pass for the row to pass, so a case that failed, errored, was skipped
or is still an expected failure (an open finding) counts as a failed check. Without a lock the tool
writes only the summary, which the nightly run publishes; with a lock and the identities observed on
the installed stack it also writes `live-regression.json` in the release promise v2 receipt shape.

Usage:
  python3 tools/live_round_receipt.py --junit live-round.xml --summary live-round.json \\
      [--platform-lock-file platform-lock.json --observed observed.json --observed-at <iso> --out receipts]
"""
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from pathlib import Path

from promise_receipt import Measured, receipt, utc_now, write_json, write_receipt

ROW = "live-regression"
OUTCOMES = ("passed", "failed", "skipped", "xfailed", "missing")


@dataclass
class RoundResult:
    counts: dict = field(default_factory=lambda: dict.fromkeys(OUTCOMES, 0))
    not_passing: list = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    @property
    def failed(self) -> int:
        return self.total - self.counts["passed"]


def _outcome(case: ElementTree.Element) -> str:
    if case.find("failure") is not None or case.find("error") is not None:
        return "failed"
    skipped = case.find("skipped")
    if skipped is None:
        return "passed"
    return "xfailed" if skipped.get("type") == "pytest.xfail" else "skipped"


def read_junit(path: Path, expected_cases: int = 0) -> RoundResult:
    """Cases the full suite collects but the report lacks (a filtered or interrupted run) count as missing."""
    result = RoundResult()
    for case in ElementTree.parse(path).getroot().iter("testcase"):
        outcome = _outcome(case)
        result.counts[outcome] += 1
        if outcome != "passed":
            result.not_passing.append({"case": f"{case.get('classname')}::{case.get('name')}", "outcome": outcome})
    if not result.total:
        raise ValueError(f"{path} records no executed cases")
    result.counts["missing"] = max(0, expected_cases - result.total)
    return result


def summary(result: RoundResult) -> dict:
    return {"schema": "honua.live-round-result/v1", "checks": {"total": result.total, "failed": result.failed},
            "counts": result.counts, "notPassing": result.not_passing}


def round_receipt(result: RoundResult, lock_bytes: bytes, observed: dict, observed_at: str) -> dict:
    return {**receipt(ROW, lock_bytes, Measured(observed, (result.total, result.failed))), "observedAt": observed_at}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--expected-cases", type=int, default=0,
                        help="cases the full suite collects; required with --platform-lock-file")
    parser.add_argument("--platform-lock-file", type=Path)
    parser.add_argument("--observed", type=Path, help="JSON object of identities observed on the installed stack")
    parser.add_argument("--observed-at", default=utc_now())
    parser.add_argument("--out", type=Path, default=Path("receipts"))
    args = parser.parse_args(argv)
    if args.platform_lock_file and args.expected_cases <= 0:
        parser.error("--expected-cases is required with --platform-lock-file")
    result = read_junit(args.junit, args.expected_cases)
    write_json(args.summary, summary(result))
    if args.platform_lock_file:
        if not args.observed:
            parser.error("--observed is required with --platform-lock-file")
        observed = json.loads(args.observed.read_text(encoding="utf-8"))
        write_receipt(args.out, round_receipt(result, args.platform_lock_file.read_bytes(), observed, args.observed_at))
    print(f"live round: {result.total} cases, {result.failed} not passing")
    return 0


if __name__ == "__main__":
    sys.exit(main())
