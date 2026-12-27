#!/usr/bin/env python3
"""Enforceable release-promotion approval gate (honua-release#44).

promote.yml turns a certified candidate into a signed, tagged, published platform release. Artifact
integrity proves *what* is released; this decision core proves *who authorised it*, and does so in a
way the release automation cannot satisfy on its own:

  * the intended settings live in git (certification/release-promotion-approval.yaml) so they are reviewable
    and diffable, and the live environment is compared against them;
  * an exact roster of HUMAN reviewers must be required by the GitHub environment, and no bot
    principal may enter it;
  * if a roster member starts the promotion, another roster member must remain eligible to approve;
  * promotion is restricted to the repository's protected default branch;
  * every failure mode — missing environment, unreadable metadata, weakened rule, expired or
    superseded attestation, automation-only reviewer — is a REFUSAL, never a pass.

The core is pure: it takes metadata the caller already fetched and returns a verdict plus a
machine-readable evidence record. It performs no network I/O, reads no token, and never emits a
secret or an approval token — only names, ids, and policy outcomes.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from candidate_binding import MAX_REQUIRED_REVIEWERS, validate_environment_metadata  # noqa: E402

PASS = "pass"
FAIL = "fail"

# Protection-rule types that cannot approve a deployment by themselves. A custom
# `deployment_protection_rule` (a GitHub App gate) CAN auto-approve, so the policy is not allowed to
# allow-list one: it would turn the approval boundary into an automated one.
KNOWN_SAFE_PROTECTION_RULE_TYPES = frozenset({"required_reviewers", "branch_policy", "wait_timer"})

# An "attestation" that never expires is not an attestation.
MAX_ATTESTATION_AGE_DAYS = 365

# Modes: `promote` is the enforcing path and requires the promotion identity to be supplied, so those
# checks cannot be skipped by simply not passing the arguments. `drift` is the read-only monitor,
# where no promotion is in flight and those two checks legitimately do not apply.
#
# `promote` is the DEFAULT so that an omitted --mode fails closed: a caller who forgets the flag gets
# the full check set and a refusal, rather than silently running the reduced one. The reduced set must
# be asked for explicitly.
MODES = ("promote", "drift")
DEFAULT_MODE = "promote"


class ApprovalPolicyError(ValueError):
    """Raised when the approval policy itself cannot be trusted."""


def _timestamp(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ApprovalPolicyError(f"{field} must be an ISO-8601 UTC timestamp")
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ApprovalPolicyError(f"{field} is not an ISO-8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ApprovalPolicyError(f"{field} must include an explicit UTC timezone offset: {value!r}")
    return parsed.astimezone(timezone.utc)


def _require_true(block: dict, key: str, where: str) -> None:
    """A control must be present and explicitly enabled — deleting the key is a weakening."""
    if key not in block:
        raise ApprovalPolicyError(
            f"{where}.{key} is required — removing a control silently disables it"
        )
    if block[key] is not True:
        raise ApprovalPolicyError(f"{where}.{key} must be true, got {block[key]!r}")


def _require_text(block: dict, key: str, where: str) -> str:
    value = block.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApprovalPolicyError(f"{where}.{key} must be a non-empty string")
    return value.strip()


def load_policy(path: Path) -> dict:
    """Load and structurally validate the approval policy.

    Every control this gate enforces must be declared HERE, present and explicitly enabled. A policy
    that simply omits a key is REFUSED rather than defaulted away: deleting
    `approval.require_prevent_self_review` (or the whole `promotion:` block) would otherwise disable a
    control with no signal, which is exactly the "weakened configuration" the gate exists to catch —
    only now weakened from inside its own settings-as-code instead of on the GitHub side.
    """
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ApprovalPolicyError(f"approval policy is unreadable: {exc}") from exc
    if not isinstance(raw, dict):
        raise ApprovalPolicyError("approval policy must be a mapping")

    environment = raw.get("environment")
    approval = raw.get("approval")
    promotion = raw.get("promotion")
    attestation = raw.get("attestation")
    for name, block in (
        ("environment", environment),
        ("approval", approval),
        ("promotion", promotion),
        ("attestation", attestation),
    ):
        if not isinstance(block, dict):
            raise ApprovalPolicyError(f"{name} block is required")

    _require_text(environment, "name", "environment")
    _require_text(environment, "repository", "environment")

    # The declared deployment-branch policy must be exactly the one the checker enforces, so the file
    # can never advertise a weaker (or merely different) intent than what is actually required.
    declared_branch_policy = environment.get("deployment_branch_policy")
    if declared_branch_policy != {"protected_branches": True, "custom_branch_policies": False}:
        raise ApprovalPolicyError(
            "environment.deployment_branch_policy must declare exactly "
            "{protected_branches: true, custom_branch_policies: false}"
        )

    allowed_types = environment.get("allowed_protection_rule_types")
    if not isinstance(allowed_types, list) or not allowed_types:
        raise ApprovalPolicyError("environment.allowed_protection_rule_types must be a non-empty list")
    unknown = sorted({str(kind) for kind in allowed_types} - KNOWN_SAFE_PROTECTION_RULE_TYPES)
    if unknown:
        raise ApprovalPolicyError(
            f"environment.allowed_protection_rule_types may not allow {unknown} — only "
            f"{sorted(KNOWN_SAFE_PROTECTION_RULE_TYPES)} are known not to approve automatically"
        )
    if "required_reviewers" not in allowed_types:
        raise ApprovalPolicyError(
            "environment.allowed_protection_rule_types must allow 'required_reviewers'"
        )

    reviewers = approval.get("required_reviewers")
    if not isinstance(reviewers, list) or not reviewers:
        raise ApprovalPolicyError("approval.required_reviewers must contain at least one reviewer")
    if len(reviewers) > MAX_REQUIRED_REVIEWERS:
        raise ApprovalPolicyError(
            f"approval.required_reviewers may contain at most {MAX_REQUIRED_REVIEWERS} reviewers"
        )

    reviewer_ids: list[int] = []
    reviewer_logins: list[str] = []
    for index, reviewer in enumerate(reviewers):
        where = f"approval.required_reviewers[{index}]"
        if not isinstance(reviewer, dict):
            raise ApprovalPolicyError(f"{where} must be a reviewer mapping")
        reviewer_id = reviewer.get("id")
        if not isinstance(reviewer_id, int) or isinstance(reviewer_id, bool) or reviewer_id <= 0:
            raise ApprovalPolicyError(f"{where}.id must be a positive integer")
        reviewer_ids.append(reviewer_id)
        reviewer_logins.append(_require_text(reviewer, "login", where).lower())
        if reviewer.get("kind") != "human":
            raise ApprovalPolicyError(f"{where}.kind must be 'human'")
    if len(set(reviewer_ids)) != len(reviewer_ids):
        raise ApprovalPolicyError("approval.required_reviewers must not contain duplicate ids")
    if len(set(reviewer_logins)) != len(reviewer_logins):
        raise ApprovalPolicyError("approval.required_reviewers must not contain duplicate logins")

    _require_true(approval, "require_prevent_self_review", "approval")
    _require_true(approval, "require_independent_promoting_actor", "approval")
    principals = approval.get("automation_principals")
    if not isinstance(principals, list) or any(
        not isinstance(name, str) or not name.strip() for name in principals
    ):
        raise ApprovalPolicyError("approval.automation_principals must be a list of names")
    automation_logins = {str(name).strip().lower() for name in principals}
    invalid_reviewers = sorted(
        login for login in reviewer_logins if login.endswith("[bot]") or login in automation_logins
    )
    if invalid_reviewers:
        raise ApprovalPolicyError(
            "approval.required_reviewers must contain only human accounts, not automation "
            f"principals: {invalid_reviewers}"
        )

    _require_true(promotion, "require_protected_default_branch", "promotion")
    _require_true(promotion, "require_promotion_from_default_branch", "promotion")

    _timestamp(attestation.get("attested_at"), "attestation.attested_at")
    _require_text(attestation, "attested_by", "attestation")
    max_age = attestation.get("max_attestation_age_days")
    if not isinstance(max_age, int) or isinstance(max_age, bool) or not 0 < max_age <= MAX_ATTESTATION_AGE_DAYS:
        raise ApprovalPolicyError(
            "attestation.max_attestation_age_days must be a positive integer no greater than "
            f"{MAX_ATTESTATION_AGE_DAYS} — a longer window is not an attestation"
        )
    if not isinstance(attestation.get("applied"), bool):
        raise ApprovalPolicyError("attestation.applied must be true or false")
    return raw


def _reviewer_rule(environment: dict) -> dict | None:
    rules = environment.get("protection_rules")
    if not isinstance(rules, list):
        return None
    for rule in rules:
        if isinstance(rule, dict) and rule.get("type") == "required_reviewers":
            return rule
    return None


def _is_automation_principal(login: object, automation_principals: list) -> bool:
    if not isinstance(login, str):
        return True  # an unnamed reviewer cannot be shown to be human
    lowered = login.strip().lower()
    if not lowered or lowered.endswith("[bot]"):
        return True
    return lowered in {str(name).strip().lower() for name in automation_principals}


def evaluate(
    policy: dict,
    *,
    environment: dict | None,
    unreadable_reason: str | None = None,
    repository: dict | None = None,
    branch: dict | None = None,
    promotion_ref: str | None = None,
    promotion_actor: str | None = None,
    promotion_actor_id: int | None = None,
    mode: str = DEFAULT_MODE,
    now: datetime | None = None,
) -> dict:
    """Return the approval-gate verdict as a machine-readable evidence record.

    Every control below is unconditional: `load_policy` has already refused a policy that omits one,
    so a check can never disappear because a key was deleted from the settings-as-code file.
    """
    if mode not in MODES:
        raise ApprovalPolicyError(f"mode must be one of {list(MODES)}, got {mode!r}")
    now = now or datetime.now(timezone.utc)
    env_policy = policy["environment"]
    approval = policy["approval"]
    promotion_policy = policy["promotion"]
    attestation = policy["attestation"]
    reviewer_policy = approval["required_reviewers"]
    expected_name = env_policy["name"]
    checks: list[dict] = []

    def record(name: str, ok: bool, why: str) -> None:
        checks.append({"check": name, "status": PASS if ok else FAIL, "why": why})

    if not isinstance(environment, dict):
        record(
            "environment-readable",
            False,
            f"environment {expected_name!r} metadata is missing or unreadable: "
            f"{unreadable_reason or 'no metadata supplied'}",
        )
        environment = None
    else:
        record("environment-readable", True, f"environment {expected_name!r} metadata was read")

    if environment is not None:
        # The #43 preflight, unchanged and unweakened except for #93's declared roster: name,
        # protected-branch-only deployment policy, exactly one required-reviewer rule, one-to-six
        # User reviewers, and the exact expected id set.
        ok, why = validate_environment_metadata(
            environment,
            expected_name=expected_name,
            expected_reviewer_ids=[reviewer["id"] for reviewer in reviewer_policy],
        )
        record("environment-policy", ok, why)

        allowed_types = env_policy["allowed_protection_rule_types"]
        rules = environment.get("protection_rules")
        observed = (
            [rule.get("type") for rule in rules if isinstance(rule, dict)]
            if isinstance(rules, list)
            else []
        )
        unexpected = sorted({str(kind) for kind in observed if kind not in allowed_types})
        record(
            "protection-rule-types",
            not unexpected,
            f"unreviewed protection rule type(s) present: {unexpected} — a rule that is not in "
            f"the policy could approve automatically"
            if unexpected
            else f"only reviewed protection rule types are configured: {sorted(set(observed))}",
        )

        rule = _reviewer_rule(environment)
        record(
            "prevent-self-review",
            bool(rule) and rule.get("prevent_self_review") is True,
            "the required-reviewer rule must have prevent_self_review enabled so the actor that "
            "starts a promotion cannot approve it"
            if not (rule and rule.get("prevent_self_review") is True)
            else "GitHub refuses an approval from the actor that started the deployment",
        )

        reviewers = (rule or {}).get("reviewers")
        live_reviewers = [
            {
                "id": entry.get("reviewer", {}).get("id"),
                "login": entry.get("reviewer", {}).get("login"),
                "type": entry.get("type"),
            }
            for entry in (reviewers if isinstance(reviewers, list) else [])
            if isinstance(entry, dict) and isinstance(entry.get("reviewer"), dict)
        ]
        automation_principals = approval["automation_principals"]
        human_reviewers = [
            reviewer
            for reviewer in live_reviewers
            if reviewer["type"] == "User"
            and not _is_automation_principal(reviewer["login"], automation_principals)
        ]
        all_reviewers_are_human = bool(live_reviewers) and len(human_reviewers) == len(live_reviewers)
        record(
            "human-reviewer",
            all_reviewers_are_human,
            "every roster member must be a named human User — an automation principal, Team, app, "
            f"or unnamed reviewer cannot be an approval authority: {live_reviewers}"
            if not all_reviewers_are_human
            else f"required reviewers are human accounts: {human_reviewers}",
        )

        expected_roster = {
            (reviewer["id"], reviewer["login"].strip().lower()) for reviewer in reviewer_policy
        }
        live_roster = {
            (reviewer["id"], reviewer["login"].strip().lower())
            for reviewer in live_reviewers
            if isinstance(reviewer["id"], int) and isinstance(reviewer["login"], str)
        }
        roster_matches = len(live_reviewers) == len(reviewer_policy) and live_roster == expected_roster
        record(
            "reviewer-matches-policy",
            roster_matches,
            f"live reviewer roster {sorted(live_roster)} does not match the attested roster "
            f"{sorted(expected_roster)} — settings drifted from "
            "certification/release-promotion-approval.yaml"
            if not roster_matches
            else f"live reviewer roster matches the attested roster {sorted(expected_roster)}",
        )

    # ── branch restriction ────────────────────────────────────────────────────────────────────
    default_branch = repository.get("default_branch") if isinstance(repository, dict) else None
    protected = branch.get("protected") if isinstance(branch, dict) else None
    named = branch.get("name") if isinstance(branch, dict) else None
    ok = bool(default_branch) and named == default_branch and protected is True
    record(
        "protected-default-branch",
        ok,
        f"default branch {default_branch!r} is protected"
        if ok
        else "could not prove the repository default branch is protected "
        f"(default={default_branch!r}, branch={named!r}, protected={protected!r})",
    )

    # In `promote` mode the promotion identity is mandatory: omitting the arguments must not be a way
    # to skip the branch and two-actor checks. In `drift` mode no promotion is in flight, so they are
    # legitimately not applicable.
    if mode == "promote" and (promotion_ref is None or not str(promotion_ref).strip()):
        record("promotion-ref", False, "promote mode requires the promotion ref, and none was supplied")
    elif promotion_ref is not None:
        record(
            "promotion-ref",
            promotion_ref == default_branch,
            f"promotion ran from {promotion_ref!r}, not the protected default branch "
            f"{default_branch!r}"
            if promotion_ref != default_branch
            else f"promotion ran from the protected default branch {promotion_ref!r}",
        )

    # ── two-actor property ────────────────────────────────────────────────────────────────────
    if mode == "promote" and promotion_actor_id is None and (
        promotion_actor is None or not str(promotion_actor).strip()
    ):
        record(
            "independent-promoting-actor",
            False,
            "promote mode requires the promoting actor, and none was supplied",
        )
    elif promotion_actor is not None or promotion_actor_id is not None:
        matching_reviewers = [
            reviewer
            for reviewer in reviewer_policy
            if (
                isinstance(promotion_actor, str)
                and promotion_actor.strip().lower() == reviewer["login"].strip().lower()
            )
            or (promotion_actor_id is not None and promotion_actor_id == reviewer["id"])
        ]
        independent_reviewers = [
            reviewer for reviewer in reviewer_policy if reviewer not in matching_reviewers
        ]
        independent_approval_possible = bool(independent_reviewers)
        if matching_reviewers and independent_reviewers:
            actor_why = (
                f"promotion actor {promotion_actor!r} is in the reviewer roster, so prevent_self_review "
                "requires approval from a different roster member: "
                f"{[reviewer['login'] for reviewer in independent_reviewers]}"
            )
        elif matching_reviewers:
            actor_why = (
                f"promotion was started by the roster's only eligible reviewer ({promotion_actor}) — "
                "no different roster member can provide independent approval"
            )
        else:
            actor_why = f"promotion actor {promotion_actor!r} is outside the reviewer roster"
        record(
            "independent-promoting-actor",
            independent_approval_possible,
            actor_why,
        )

    # ── attestation freshness + drift ─────────────────────────────────────────────────────────
    attested_at = _timestamp(attestation["attested_at"], "attestation.attested_at")
    max_age = attestation["max_attestation_age_days"]
    expires = attested_at + timedelta(days=max_age)
    record(
        "attestation-fresh",
        now <= expires,
        f"the release-promotion approval attestation expired on {expires.date().isoformat()} — re-review "
        "the live settings and refresh attestation.attested_at"
        if now > expires
        else f"attestation from {attested_at.date().isoformat()} is valid until {expires.date().isoformat()}",
    )
    if environment is not None:
        updated_at = environment.get("updated_at")
        if isinstance(updated_at, str) and updated_at.strip():
            try:
                changed = _timestamp(updated_at, "environment.updated_at")
            except ApprovalPolicyError:
                changed = None
            if changed is None:
                record("attestation-current", False, f"environment updated_at is unparseable: {updated_at!r}")
            else:
                record(
                    "attestation-current",
                    changed <= attested_at,
                    f"the release-promotion environment was modified at {changed.isoformat()}, after the "
                    f"last attestation at {attested_at.isoformat()} — review the change and re-attest"
                    if changed > attested_at
                    else "the live environment has not been modified since the last attestation",
                )
        else:
            record("attestation-current", False, "environment metadata carries no updated_at timestamp")

    failed = [check for check in checks if check["status"] != PASS]
    status = FAIL if failed else PASS
    why = (
        "; ".join(check["why"] for check in failed)
        if failed
        else f"environment {expected_name!r} enforces an independent human approval for release promotion"
    )
    return {
        "gate": "release-promotion-approval",
        "status": status,
        "why": why,
        "mode": mode,
        "environment": expected_name,
        "repository": env_policy["repository"],
        "expected_reviewers": [
            {"id": reviewer["id"], "login": reviewer["login"]} for reviewer in reviewer_policy
        ],
        "generatedAt": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "checks": checks,
    }


def _reject_json_constant(constant: str) -> None:
    raise ValueError(f"non-standard JSON constant {constant!r}")


def _read_json(path: Path | None) -> tuple[dict | None, str | None]:
    if path is None:
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return None, f"{path.name} is not readable JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"{path.name} must contain a JSON object"
    return data, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--environment-metadata", type=Path, default=None)
    parser.add_argument(
        "--unreadable-reason",
        default=None,
        help="why the environment could not be read (pass an HTTP status, never a token)",
    )
    parser.add_argument("--repository-metadata", type=Path, default=None)
    parser.add_argument("--branch-metadata", type=Path, default=None)
    parser.add_argument("--promotion-ref", default=None)
    parser.add_argument("--promotion-actor", default=None)
    parser.add_argument("--promotion-actor-id", type=int, default=None)
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=DEFAULT_MODE,
        help=(
            "promote (default, fail-closed) = enforcing path, requires the promotion identity; "
            "drift = read-only monitor, which omits the promotion checks and must be asked for"
        ),
    )
    parser.add_argument("--evidence-out", type=Path, default=None)
    args = parser.parse_args(argv)

    try:
        policy = load_policy(args.policy)
        environment, env_error = _read_json(args.environment_metadata)
        repository, _ = _read_json(args.repository_metadata)
        branch, _ = _read_json(args.branch_metadata)
        evidence = evaluate(
            policy,
            environment=environment,
            unreadable_reason=args.unreadable_reason or env_error,
            repository=repository,
            branch=branch,
            promotion_ref=args.promotion_ref,
            promotion_actor=args.promotion_actor,
            promotion_actor_id=args.promotion_actor_id,
            mode=args.mode,
        )
    except ApprovalPolicyError as exc:
        evidence = {
            "gate": "release-promotion-approval",
            "status": FAIL,
            "why": f"approval policy is not trustworthy: {exc}",
            "checks": [],
        }

    if args.evidence_out is not None:
        args.evidence_out.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")

    print(f"== release-promotion approval gate — {evidence['status'].upper()} ==")
    for check in evidence.get("checks", []):
        print(f"  [{check['status']}] {check['check']}: {check['why']}")
    print(f"{'OK' if evidence['status'] == PASS else 'REFUSED'}: {evidence['why']}")
    return 0 if evidence["status"] == PASS else 1


if __name__ == "__main__":
    raise SystemExit(main())
