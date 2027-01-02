"""Deterministic rendering for Honua AI Guardrails evidence packs and checklists."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

PACK_SCHEMA = "honua.ai-guardrails-evidence-pack/v1"
RECEIPT_SCHEMA = "honua.release-promise-receipt/v1"
ROW_ID = "security-ai-compliance"
CANONICAL_STATUSES = (
    "PROVEN_TODAY",
    "P0_PRE_GA",
    "P1_POST_GA",
    "CUSTOMER_RESPONSIBILITY",
    "N/A",
)


def _format_control_entry(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "controlId": item["controlId"],
        "title": item["title"],
        "declaredStatus": item["declaredStatus"],
        "verifiedStatus": item["verifiedStatus"],
        "publicClaimAllowed": item["publicClaimAllowed"],
        "evidenceRefs": item["evidenceRefs"],
        "sourceInvariantsPassed": item["sourceInvariantsPassed"],
        "mappings": item["mappings"],
        "failures": item["failures"],
    }


def _summarize_controls(controls: list[dict[str, Any]], profile: str) -> dict[str, Any]:
    counts = {status: 0 for status in CANONICAL_STATUSES}
    drifted = 0
    for item in controls:
        declared = item["declaredStatus"]
        counts[declared] = counts.get(declared, 0) + 1
        if item["drifted"]:
            drifted += 1
    p0_blocked = profile == "ga" and counts["P0_PRE_GA"] > 0
    verdict = "PASS" if drifted == 0 and not p0_blocked else "FAIL"
    return {**counts, "driftedControls": drifted, "verdict": verdict}


def build_evidence_pack(
    header: dict[str, Any],
    controls: list[dict[str, Any]],
    bound_receipts: list[dict[str, Any]],
) -> dict[str, Any]:
    """Assemble the canonical candidate-bound AI guardrails evidence pack."""
    candidate = header["candidate"]
    return {
        "schema": PACK_SCHEMA,
        "releaseLabel": header["releaseLabel"],
        "profile": header["profile"],
        "generatedAt": header["generatedAt"],
        "disclaimer": header["disclaimer"],
        "candidate": {
            "serverSha": candidate["serverSha"],
            "imageDigest": candidate["imageDigest"],
            "platformLockDigest": candidate["platformLockDigest"],
            "complianceMatrixSha256": candidate["complianceMatrixSha256"],
        },
        "summary": _summarize_controls(controls, header["profile"]),
        "boundReceipts": sorted(bound_receipts, key=lambda r: r["row"]),
        "controls": [_format_control_entry(item) for item in controls],
    }


def build_promise_receipt(pack: dict[str, Any]) -> dict[str, Any]:
    """Build a honua.release-promise-receipt/v1 receipt for security-ai-compliance."""
    cand = pack["candidate"]
    summary = pack["summary"]
    passed = summary["verdict"] == "PASS"
    return {
        "schema": RECEIPT_SCHEMA,
        "row": ROW_ID,
        "status": "PASS" if passed else "FAIL",
        "serverSha": cand["serverSha"],
        "imageDigest": cand["imageDigest"],
        "platformLockDigest": cand["platformLockDigest"],
        "observedAt": pack["generatedAt"],
        "assertions": {
            "live": True,
            "driftedControls": summary["driftedControls"],
            "zeroVaporware": passed,
        },
    }


def _format_mappings(mappings: dict[str, list[str]]) -> str:
    return "; ".join(f"{fw}: {', '.join(ids)}" for fw, ids in sorted(mappings.items()))


def _render_header_lines(pack: dict[str, Any]) -> list[str]:
    cand, summary = pack["candidate"], pack["summary"]
    lines = [
        f"# Honua AI Guardrails Compliance Checklist — {pack['releaseLabel']}",
        "",
        f"> **Non-Certification Notice:** {pack['disclaimer']}",
        "",
        "## Candidate Identity",
        "",
        f"- **Profile:** `{pack['profile']}`",
        f"- **Generated At:** `{pack['generatedAt']}`",
        f"- **Server SHA:** `{cand['serverSha']}`",
        f"- **Image Digest:** `{cand['imageDigest']}`",
        f"- **Platform Lock Digest:** `{cand['platformLockDigest']}`",
        f"- **Compliance Matrix SHA-256:** `{cand['complianceMatrixSha256']}`",
        f"- **Verdict:** `{summary['verdict']}` (`driftedControls={summary['driftedControls']}`)",
        "",
        "## Status Summary",
        "",
        "| Status | Count |",
        "| :--- | ---: |",
    ]
    lines.extend(f"| `{status}` | {summary.get(status, 0)} |" for status in CANONICAL_STATUSES)
    return lines


def _render_controls_lines(controls: list[dict[str, Any]]) -> list[str]:
    lines = [
        "",
        "## Control-to-Evidence Alignment Matrix",
        "",
        "| Control | Status | Public Claim | Frameworks | Evidence Refs | Invariants |",
        "| :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for ctrl in controls:
        refs = ", ".join(f"`{r}`" for r in ctrl["evidenceRefs"]) or "—"
        inv = "PASS" if ctrl["sourceInvariantsPassed"] else "FAIL"
        pub = "Yes" if ctrl["publicClaimAllowed"] else "No"
        fw_text = _format_mappings(ctrl["mappings"])
        lines.append(
            f"| `{ctrl['controlId']}` {ctrl['title']} | `{ctrl['verifiedStatus']}` | {pub} "
            f"| {fw_text} | {refs} | {inv} |"
        )
    return lines


SIGNING_WORKFLOW_BY_PROFILE = {
    "ga": "promote.yml",
    "rc": "rc-release.yml",
}


def _render_verification_lines(profile: str) -> list[str]:
    workflow = SIGNING_WORKFLOW_BY_PROFILE.get(profile)
    if workflow is None:
        raise ValueError(f"unsupported compliance profile for verification identity: {profile!r}")
    identity = f"https://github.com/honua-io/honua-release/.github/workflows/{workflow}@refs/heads/trunk"
    return [
        "",
        "## Independent Cryptographic Verification",
        "",
        "Verify the keyless Sigstore bundles attached to the GitHub Release:",
        "",
        "```bash",
        "cosign verify-blob ai-guardrails-evidence-pack.json \\",
        "  --bundle ai-guardrails-evidence-pack.json.bundle \\",
        f"  --certificate-identity '{identity}' \\",
        "  --certificate-oidc-issuer https://token.actions.githubusercontent.com",
        "",
        "cosign verify-blob AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md \\",
        "  --bundle AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md.bundle \\",
        f"  --certificate-identity '{identity}' \\",
        "  --certificate-oidc-issuer https://token.actions.githubusercontent.com",
        "```",
        "",
    ]


def render_checklist_markdown(pack: dict[str, Any]) -> str:
    """Render deterministic AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md with Cosign commands."""
    lines = [
        *_render_header_lines(pack),
        *_render_controls_lines(pack["controls"]),
        *_render_verification_lines(pack["profile"]),
    ]
    return "\n".join(lines)


def write_outputs(out_dir: Path, pack: dict[str, Any], receipt_out: Path | None = None) -> None:
    """Write canonical sorted JSON pack, rendered checklist, and optional promise receipt."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "ai-guardrails-evidence-pack.json").write_text(
        json.dumps(pack, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "AI-GUARDRAILS-COMPLIANCE-CHECKLIST.md").write_text(
        render_checklist_markdown(pack), encoding="utf-8"
    )
    if receipt_out is not None:
        receipt_out.parent.mkdir(parents=True, exist_ok=True)
        receipt = build_promise_receipt(pack)
        receipt_out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
