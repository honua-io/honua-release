"""AI compliance evidence taken from the release promise v2 report that admitted the candidate.

The compliance matrix names promise v1 rows. ADMISSION_ROWS gives the v2 row whose receipt can pass only when
the same assertions held: agent-default-deny counts every assertion of the agent safety verdict, install checks
the Hardened profile, runs-itself includes operates-11, aot-soak applies the soak rigor rules, and supply needs
both the SBOM and the scan receipt. A v1 row that is not listed has no v2 evidence, so its controls fail.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

import rc_gate_window as w
from execution_order import instant
import release_promise_v2 as promise

ADMISSION_ROWS = {
    "security-agent-default-deny": "agent-default-deny",
    "security-hardened": "install",
    "security-open-high": promise.SECURITY_SUMMARY_ROW,
    "supply-sbom": "supply",
    "supply-scan": "supply",
    "operates-11": "runs-itself",
    "aot-memory-soak": "aot-soak",
}


def _candidate_rows(report: dict[str, Any], candidate: w.Candidate) -> dict[str, dict[str, Any]]:
    expected = {"server_sha": candidate.server_sha, "server_digest": candidate.server_digest,
                "platform_lock": candidate.platform_lock}
    if report.get("schema") != promise.REPORT_SCHEMA or report.get("admissible") is not True:
        raise ValueError("the release promise v2 report does not admit a candidate")
    if report.get("candidate") != expected or report.get("candidateId") != candidate.platform_lock:
        raise ValueError("the release promise v2 report admits another candidate")
    rows = report.get("rows")
    if not isinstance(rows, list) or tuple(row.get("id") for row in rows) != promise.ROW_IDS:
        raise ValueError("the release promise v2 report does not hold every row once")
    return {row["id"]: row for row in rows}


def _receipts(row: dict[str, Any]) -> list[dict[str, Any]]:
    if row["id"] == promise.SECURITY_SUMMARY_ROW:
        return [{"workflow": promise.MANIFEST_INPUT, "runId": 0, "observedAt": row["observedAt"],
                 "receiptSha256": f"sha256:{row['summarySha256']}"}]
    return row["receipts"]


class AdmittedRows:
    """Proves a control's promise rows from an admission report; a waived row is not evidence."""

    def __init__(self, report: dict[str, Any], candidate: w.Candidate, now: dt.datetime) -> None:
        self._rows = _candidate_rows(report, candidate)
        self._now = now
        self._oldest = now - dt.timedelta(days=promise.load_contract()["windowDays"])

    def __call__(self, requirements: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
        named = requirements["promiseRows"]
        failures = [f"release promise v2 has no row for {name}" for name in named if name not in ADMISSION_ROWS]
        bound: list[dict[str, Any]] = []
        for row_id in dict.fromkeys(ADMISSION_ROWS[name] for name in named if name in ADMISSION_ROWS):
            problem = self._problem(self._rows[row_id])
            if problem:
                failures.append(f"promise row {row_id} {problem}")
            else:
                bound += [{"row": row_id, "status": "PASS", **receipt} for receipt in _receipts(self._rows[row_id])]
        return failures, bound

    def _problem(self, row: dict[str, Any]) -> str | None:
        if row.get("status") != "PASS":
            return f"status={row.get('status')}"
        observed = [instant(receipt["observedAt"]) for receipt in _receipts(row)]
        if not observed or any(at is None or not self._oldest <= at <= self._now for at in observed):
            return "has no receipt inside the promise window"
        return None
