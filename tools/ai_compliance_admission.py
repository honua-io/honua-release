"""AI compliance evidence taken from the release promise v2 report that admitted the candidate.

The compliance matrix names promise v1 rows. ADMISSION_ROWS gives the v2 row that covers each one and the
assertions its passing receipt proves. A v1 row that is not listed, or a required assertion the v2 row does not
prove, has no evidence, so its controls fail.
"""
from __future__ import annotations

import datetime as dt
from typing import Any, NamedTuple

import evidence_age
import rc_gate_window as w
from execution_order import instant
import release_promise_v2 as promise


class Proof(NamedTuple):
    row: str
    assertions: dict[str, Any]

    def covers(self, required: dict[str, Any]) -> bool:
        return all(name in self.assertions and type(self.assertions[name]) is type(value)
                   and self.assertions[name] == value for name, value in required.items())


ADMISSION_ROWS = {
    "security-agent-default-deny": Proof("agent-default-deny", dict.fromkeys(promise.AGENT_DENIAL_ASSERTIONS, True)),
    "security-hardened": Proof("install", {"live": True, "protectionProfile": "Hardened"}),
    "security-open-high": Proof(promise.SECURITY_SUMMARY_ROW, {}),
    "supply-sbom": Proof("supply", {"producerPassed": True}),
    "supply-scan": Proof("supply", {"producerPassed": True}),
    "operates-11": Proof("runs-itself", {"live": True}),
    "aot-memory-soak": Proof("aot-soak", {"live": True}),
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


def _distinct(items: list) -> list:
    return [item for index, item in enumerate(items) if item not in items[:index]]


class AdmittedRows:
    """Proves a control's promise rows from an admission report; only a passing row is evidence."""

    def __init__(self, report: dict[str, Any], candidate: w.Candidate, now: dt.datetime) -> None:
        self._rows = _candidate_rows(report, candidate)
        self._now = now
        self._producers = {row["id"]: row["producer"] for row in promise.load_contract()["rows"]}

    def __call__(self, requirements: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
        required = requirements.get("requiredAssertions") or {}
        failures: list[str] = []
        bound: list[dict[str, Any]] = []
        for name in requirements["promiseRows"]:
            proof = ADMISSION_ROWS.get(name)
            problem = self._problem(proof, required) if proof else f"release promise v2 has no row for {name}"
            if problem:
                failures.append(problem)
            else:
                bound += [{"row": proof.row, "status": "PASS", **receipt} for receipt in _receipts(self._rows[proof.row])]
        return _distinct(failures), _distinct(bound)

    def _problem(self, proof: Proof, required: dict[str, Any]) -> str | None:
        row = self._rows[proof.row]
        if not proof.covers(required):
            return f"promise row {proof.row} does not prove required assertions"
        if row.get("status") != "PASS":
            return f"promise row {proof.row} status={row.get('status')}"
        observed = [instant(receipt["observedAt"]) for receipt in _receipts(row)]
        oldest = evidence_age.oldest_allowed(self._producers[proof.row], self._now)
        if not observed or any(at is None or at > self._now or (oldest is not None and at < oldest) for at in observed):
            return f"promise row {proof.row} has no receipt of an age that the row allows"
        return None
