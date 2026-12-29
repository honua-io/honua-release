#!/usr/bin/env python3
"""Record a failed fragment for every expected gate check that left no readable verdict.

A gate report is assembled from the fragments its check jobs uploaded, so a job that died before
its upload would drop out of the report and the survivors would decide the verdict alone.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

STATUSES = frozenset({"pass", "fail", "blocked", "skipped"})


def fragment_problem(path: Path, gate: str) -> str | None:
    if not path.is_file():
        return "no fragment was emitted: the check job did not run or stopped before recording a result"
    try:
        fragment = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return "the emitted fragment is not JSON"
    if not isinstance(fragment, dict) or fragment.get("gate") != gate:
        return "the emitted fragment is not this check's"
    if str(fragment.get("status")) not in STATUSES:
        return "the emitted fragment has no recognised status"
    return None


def require_fragments(directory: Path, gates: list[str], run_url: str) -> list[str]:
    """The gates recorded as failed because their own fragment was missing or unreadable."""
    directory.mkdir(parents=True, exist_ok=True)
    failed = []
    for gate in gates:
        path = directory / f"{gate}.json"
        problem = fragment_problem(path, gate)
        if problem is None:
            continue
        failed.append(gate)
        print(f"::error::{gate}: {problem}")
        path.write_text(json.dumps({"gate": gate, "status": "fail", "source": "missing", "why": problem,
                                    "enforcement": "strict", "evidence_url": run_url}) + "\n", encoding="utf-8")
    return failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fragments", type=Path, required=True)
    parser.add_argument("--run-url", required=True)
    parser.add_argument("gates", nargs="+")
    args = parser.parse_args(argv)
    require_fragments(args.fragments, args.gates, args.run_url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
