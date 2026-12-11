#!/usr/bin/env python3
"""Import and review one fixed guardrail-policy update through Terraform only."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

from digests import ascii_canonical_bytes, sha256_hex

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "certification/cloud-cell-inventory"
ROLE = "honua-release-cicd"
POLICY = "release-cicd-guardrails"
ADDRESS = "aws_iam_role_policy.inventory"
READ_ACTION = "lambda:ListVersionsByFunction"
# The canary model allowlist before and after (must match main.tf local.canary_models exactly).
CANARY_MODELS_BEFORE = [
    "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-4-5-20250929-v1:0",
    "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-4-5-20250929-v1:0",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-4-5-20250929-v1:0",
]
CANARY_MODELS = [
    "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-5-5",
    "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-4-6",
    "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-4-6",
    "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-4-6",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-4-6",
    "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.openai.gpt-6.1-terra",
    "arn:aws:bedrock:us-east-1::foundation-model/openai.gpt-6.1-terra",
    "arn:aws:bedrock:us-east-2::foundation-model/openai.gpt-6.1-terra",
    "arn:aws:bedrock:us-west-2::foundation-model/openai.gpt-6.1-terra",
    "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-opus-5-5",
    "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-opus-5-5",
    "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-opus-5-5",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-opus-5-5",
    "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.openai.gpt-6.1-sol",
    "arn:aws:bedrock:us-east-1::foundation-model/openai.gpt-6.1-sol",
    "arn:aws:bedrock:us-east-2::foundation-model/openai.gpt-6.1-sol",
    "arn:aws:bedrock:us-west-2::foundation-model/openai.gpt-6.1-sol",
]
APPLIED_CANARY_MODELS = CANARY_MODELS[:12]
CERTIFICATION_REGION = "us-east-1"
CUSTODY_KEY_VARIABLES = {
    "key_ring_key_arn": "HONUA_AWS_KMS_KEY_RING_KEY_ARN",
    "connection_key_arn": "HONUA_AWS_KMS_CONNECTION_KEY_ARN",
    "transcript_signing_key_arn": "HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN",
}
WRAPPING_PURPOSES = {
    "key_ring_key_arn": ("CanaryKeyRingWrapping", "Honua.Server.DataProtectionKeyRing.v1"),
    "connection_key_arn": ("CanarySavedConnectionWrapping", "Honua.Server.SavedConnection.v1"),
}
WRAPPING_ACTIONS = ["kms:Encrypt", "kms:Decrypt"]
SIGNING_ACTIONS = ["kms:Sign", "kms:Verify", "kms:GetPublicKey"]
KEY_ARN = re.compile(r"arn:aws:kms:[a-z]{2}(-[a-z]+)+-[0-9]:([0-9]{12}):key/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(value):
    return sha256_hex(ascii_canonical_bytes(value))


def write_receipt(path, value):
    """Keep the prior parseable uncertainty record until replacement is complete."""
    temporary = path.with_name(path.name + ".pending")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.write(json.dumps(value, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def custody_keys(environment, account):
    """Key ARNs resolved from the custody aliases, all owned by the deployment account."""
    keys = {name: environment.get(variable, "") for name, variable in CUSTODY_KEY_VARIABLES.items()}
    for name, arn in keys.items():
        match = KEY_ARN.fullmatch(arn)
        require(match is not None, f"{CUSTODY_KEY_VARIABLES[name]} must be a full KMS key ARN")
        require(match.group(2) == account, f"{CUSTODY_KEY_VARIABLES[name]} belongs to another account")
    return keys


def custody_statements(keys):
    rows = [{"Sid": sid, "Effect": "Allow", "Action": WRAPPING_ACTIONS, "Resource": keys[name],
             "Condition": {"StringEquals": {"kms:EncryptionContext:HonuaPurpose": purpose}}}
            for name, (sid, purpose) in WRAPPING_PURPOSES.items()]
    rows.append({"Sid": "CanaryTranscriptSigning", "Effect": "Allow", "Action": SIGNING_ACTIONS,
                 "Resource": keys["transcript_signing_key_arn"]})
    rows.append({"Sid": "CustodyKmsOnlyNamedKeysOutsideCertificationRegion", "Effect": "Deny",
                 "Action": WRAPPING_ACTIONS + SIGNING_ACTIONS, "NotResource": list(keys.values()),
                 "Condition": {"StringNotEquals": {"aws:RequestedRegion": CERTIFICATION_REGION}}})
    return rows


def applied_policy(before):
    return guardrail_revision(before, APPLIED_CANARY_MODELS)


def desired_policy(before, keys):
    after = guardrail_revision(before, CANARY_MODELS)
    region = [row for row in after["Statement"] if row["Sid"] == "CertificationRegionOnly"]
    require(len(region) == 1 and region[0]["Effect"] == "Deny"
            and region[0]["Condition"] == {"StringNotEquals": {"aws:RequestedRegion": CERTIFICATION_REGION}},
            "certification region guardrail snapshot differs")
    region[0]["NotAction"] = region[0]["NotAction"] + WRAPPING_ACTIONS + SIGNING_ACTIONS
    after["Statement"].extend(custody_statements(keys))
    return after


def guardrail_revision(before, models):
    after = copy.deepcopy(before)
    rows = [row for row in after["Statement"] if row["Sid"] == "DenyStandingTaggedResources"]
    require(len(rows) == 1 and rows[0] == {
        "Sid": "DenyStandingTaggedResources", "Effect": "Deny", "Action": "*", "Resource": "*",
        "Condition": {"StringEquals": {"aws:ResourceTag/Environment": ["cert", "demo"]}},
    }, "standing policy snapshot differs")
    del rows[0]["Action"]
    rows[0]["NotAction"] = [READ_ACTION]
    bedrock = [row for row in after["Statement"] if row["Sid"] == "BedrockInvokeOnlyCanaryModel"]
    require(len(bedrock) == 1 and bedrock[0]["Effect"] == "Deny"
            and bedrock[0].get("NotResource") == CANARY_MODELS_BEFORE, "canary model guardrail snapshot differs")
    bedrock[0]["NotResource"] = list(models)
    return after


def validate_plan(plan, priors, desired, observed):
    require(observed in [*priors, desired], "unreviewed live policy drift")
    changes = plan.get("resource_changes", [])
    require(len(changes) == 1, "plan must contain exactly the fixed inline policy")
    row = changes[0]
    require(row.get("address") == ADDRESS and row.get("mode") == "managed"
            and row.get("type") == "aws_iam_role_policy", "wrong resource identity")
    change = row["change"]
    require(change.get("actions") in (["update"], ["no-op"]), "only in-place update or unchanged import is allowed")
    require(change.get("importing", {}).get("id") == ROLE + ":" + POLICY, "fixed import identity required")
    for name, expected in (("before", observed), ("after", desired)):
        values = change.get(name) or {}
        require(values.get("name") == POLICY and values.get("role") == ROLE, "role or policy identity changed")
        require(json.loads(values.get("policy", "null")) == expected, "planned policy differs from reviewed bytes")
    require(not change.get("replace_paths"), "replacement is forbidden")
    require(not plan.get("deferred_changes"), "deferred changes are forbidden")
    require(not plan.get("resource_drift"), "unexpected resource drift")
    return {"importId": ROLE + ":" + POLICY, "actions": change["actions"],
            "beforeSha256": digest(observed), "afterSha256": digest(desired)}


def confirm_policy(observe, priors, desired, *, sleep=time.sleep, attempts=20, delay=3):
    """Allow bounded IAM propagation of a reviewed prior revision, never new drift."""
    require(attempts > 0, "positive observation bound required")
    for attempt in range(attempts):
        current = observe()
        if current == desired:
            return True
        require(current in priors, "unreviewed policy observed after apply")
        if attempt + 1 < attempts:
            sleep(delay)
    return False


def terraform_runner(work, log, environment):
    def terraform(*args, output=None):
        command = ["terraform", "-chdir=" + str(work), *args]
        with log.open("ab") as errors:
            if output is None:
                subprocess.run(command, check=True, stdout=errors, stderr=errors, env=environment)
            else:
                with output.open("wb") as stream:
                    subprocess.run(command, check=True, stdout=stream, stderr=errors, env=environment)
    return terraform


def run(mode):
    require(mode in ("plan", "deploy"), "unknown deployment mode")
    require(os.environ.get("GITHUB_REPOSITORY") == "honua-io/honua-iac"
            and os.environ.get("GITHUB_REF") == "refs/heads/trunk"
            and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_WORKFLOW_REF") ==
            "honua-io/honua-iac/.github/workflows/release-cell-inventory-policy.yml@refs/heads/trunk",
            "only the checked protected-trunk deployment workflow may execute")
    import boto3
    account = boto3.client("sts").get_caller_identity()["Account"]
    require(account == "585192672263", "wrong account")
    keys = custody_keys(os.environ, account)
    iam = boto3.client("iam", region_name="us-east-1")
    original = json.loads((SOURCE / "guardrails.before.json").read_text())
    priors = [original, applied_policy(original)]
    desired = desired_policy(original, keys)

    def observe():
        return iam.get_role_policy(RoleName=ROLE, PolicyName=POLICY)["PolicyDocument"]

    observed = observe()
    require(observed in [*priors, desired], "live policy changed; reconcile source before deployment")
    private = Path(os.environ["RUNNER_TEMP"]) / "cell-inventory-private"
    private.mkdir(mode=0o700, exist_ok=False)
    work = private / "root"
    shutil.copytree(SOURCE, work)
    log = private / "terraform.log"
    terraform = terraform_runner(work, log, {**os.environ, **{"TF_VAR_" + name: arn for name, arn in keys.items()}})

    terraform("init", "-backend=false", "-input=false", "-lockfile=readonly", "-no-color")
    terraform("validate", "-no-color")
    terraform("plan", "-input=false", "-out=reviewed.tfplan", "-no-color")
    plan_path = private / "plan.json"
    terraform("show", "-json", "reviewed.tfplan", output=plan_path)
    review = validate_plan(json.loads(plan_path.read_text()), priors, desired, observed)
    saved = work / "reviewed.tfplan"
    plan_hash = hashlib.sha256(saved.read_bytes()).hexdigest()
    review.update({"schema": "honua.cloud-cell-inventory-policy/v1", "mode": mode,
                   "sourceSha": os.environ["RELEASE_ROOT_SHA"], "runId": os.environ["GITHUB_RUN_ID"],
                   "savedPlanSha256": plan_hash, "applyAttempted": False,
                   "applied": False, "observedDesired": observed == desired})
    receipt = Path(os.environ["RUNNER_TEMP"]) / "cell-inventory-review.json"
    write_receipt(receipt, review)
    if mode == "deploy":
        require(observe() == observed, "live policy changed after planning")
        require(hashlib.sha256(saved.read_bytes()).hexdigest() == plan_hash, "saved plan changed")
        review.update({"applyAttempted": True, "applied": None, "observedDesired": None})
        write_receipt(receipt, review)
        terraform("apply", "-input=false", "-no-color", "reviewed.tfplan")
        review["applied"] = True
        write_receipt(receipt, review)
        review["observedDesired"] = confirm_policy(observe, priors, desired)
        write_receipt(receipt, review)
        require(review["observedDesired"], "live policy did not converge within the observation bound")
    print("Reviewed exactly one fixed inline policy; metadata-only receipt retained.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("plan", "deploy"))
    run(parser.parse_args().mode)
