"""Refuse mutations outside the single reviewed Lambda inventory exception."""
import copy
import json

import pytest
import cloud_cell_inventory_policy as inventory

from cloud_cell_inventory_policy import (
    ADDRESS, APPLIED_CANARY_MODELS, CANARY_MODELS, CUSTODY_KEY_VARIABLES, POLICY, READ_ACTION, ROLE, SOURCE,
    applied_policy, confirm_policy, custody_keys, desired_policy, validate_plan,
)

ACCOUNT = "111122223333"
KEY_ARNS = {variable: f"arn:aws:kms:us-west-2:{ACCOUNT}:key/00000000-0000-4000-8000-00000000000{index}"
            for index, variable in enumerate(CUSTODY_KEY_VARIABLES.values(), 1)}
KMS_ACTIONS = ["kms:Encrypt", "kms:Decrypt", "kms:Sign", "kms:Verify", "kms:GetPublicKey"]


def keys():
    return custody_keys(KEY_ARNS, ACCOUNT)


def inputs():
    before = json.loads((SOURCE / "guardrails.before.json").read_text())
    after = desired_policy(before, keys())
    values = {"name": POLICY, "role": ROLE}
    plan = {"resource_changes": [{"address": ADDRESS, "type": "aws_iam_role_policy", "mode": "managed",
        "change": {"actions": ["update"], "importing": {"id": ROLE + ":" + POLICY},
                   "before": {**values, "policy": json.dumps(before)},
                   "after": {**values, "policy": json.dumps(after)}}}]}
    return before, after, plan


def test_only_standing_version_inventory_is_excepted():
    before, after, plan = inputs()
    assert len(after["Statement"]) == len(before["Statement"]) + 4
    for old, new in zip(before["Statement"], after["Statement"]):
        if old["Sid"] == "DenyStandingTaggedResources":
            expected = copy.deepcopy(old)
            del expected["Action"]
            expected["NotAction"] = [READ_ACTION]
            assert new == expected and new["Effect"] == "Deny"
        elif old["Sid"] == "BedrockInvokeOnlyCanaryModel":
            expected = copy.deepcopy(old)
            expected["NotResource"] = CANARY_MODELS
            assert new == expected and new["Effect"] == "Deny" and new["Action"] == old["Action"]
        elif old["Sid"] == "CertificationRegionOnly":
            assert new == {**old, "NotAction": old["NotAction"] + KMS_ACTIONS}
        else:
            assert old == new
    assert validate_plan(plan, [before], after, before)["actions"] == ["update"]


def test_custody_grants_are_purpose_bound_to_the_named_keys():
    before, after, _ = inputs()
    ring, connection, signing, deny = after["Statement"][len(before["Statement"]):]
    purpose = "kms:EncryptionContext:HonuaPurpose"
    assert ring == {"Sid": "CanaryKeyRingWrapping", "Effect": "Allow", "Action": ["kms:Encrypt", "kms:Decrypt"],
                    "Resource": KEY_ARNS["HONUA_AWS_KMS_KEY_RING_KEY_ARN"],
                    "Condition": {"StringEquals": {purpose: "Honua.Server.DataProtectionKeyRing.v1"}}}
    assert connection["Resource"] == KEY_ARNS["HONUA_AWS_KMS_CONNECTION_KEY_ARN"]
    assert connection["Condition"] == {"StringEquals": {purpose: "Honua.Server.SavedConnection.v1"}}
    assert signing == {"Sid": "CanaryTranscriptSigning", "Effect": "Allow", "Action": KMS_ACTIONS[2:],
                       "Resource": KEY_ARNS["HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN"]}
    assert deny["Effect"] == "Deny" and deny["Action"] == KMS_ACTIONS
    assert deny["NotResource"] == list(KEY_ARNS.values())
    assert deny["Condition"] == {"StringNotEquals": {"aws:RequestedRegion": "us-east-1"}}


@pytest.mark.parametrize("value", ["", "alias/honua/canary/key-ring", "arn:aws:kms:us-west-2:111122223333:alias/x",
                                   "arn:aws:kms:us-west-2:444455556666:key/00000000-0000-4000-8000-000000000001"])
def test_custody_keys_must_be_full_key_arns_in_the_deployment_account(value):
    with pytest.raises(ValueError, match="HONUA_AWS_KMS_KEY_RING_KEY_ARN"):
        custody_keys({**KEY_ARNS, "HONUA_AWS_KMS_KEY_RING_KEY_ARN": value}, ACCOUNT)


def test_applied_revision_is_an_accepted_prior():
    before, after, plan = inputs()
    applied = applied_policy(before)
    plan["resource_changes"][0]["change"]["before"]["policy"] = json.dumps(applied)
    assert applied["Statement"][-1]["NotResource"] == APPLIED_CANARY_MODELS
    assert validate_plan(plan, [before, applied], after, applied)["actions"] == ["update"]


def test_completed_update_can_be_reimported_without_resetting_policy():
    before, after, plan = inputs()
    change = plan["resource_changes"][0]["change"]
    change["actions"] = ["no-op"]
    change["before"] = copy.deepcopy(change["after"])
    assert validate_plan(plan, [before], after, after)["actions"] == ["no-op"]


@pytest.mark.parametrize("actions", [["create"], ["delete"], ["delete", "create"], ["create", "delete"]])
def test_creation_deletion_and_replacement_refused(actions):
    before, after, plan = inputs()
    plan["resource_changes"][0]["change"]["actions"] = actions
    with pytest.raises(ValueError, match="in-place"):
        validate_plan(plan, [before], after, before)


@pytest.mark.parametrize("field,value", [("role", "other"), ("name", "other"), ("policy", '{"Statement":[]}')])
@pytest.mark.parametrize("side", ["before", "after"])
def test_wrong_identity_or_policy_refused(field, value, side):
    before, after, plan = inputs()
    plan["resource_changes"][0]["change"][side][field] = value
    with pytest.raises(ValueError):
        validate_plan(plan, [before], after, before)


def test_undeclared_live_drift_refused():
    before, after, plan = inputs()
    drift = copy.deepcopy(before)
    drift["Statement"].pop()
    with pytest.raises(ValueError, match="live policy drift"):
        validate_plan(plan, [before], after, drift)


@pytest.mark.parametrize("mutation", ["extra", "missing", "import", "address", "deferred", "drift"])
def test_only_exact_complete_import_plan_allowed(mutation):
    before, after, plan = inputs()
    row = plan["resource_changes"][0]
    if mutation == "extra":
        plan["resource_changes"].append(copy.deepcopy(row))
    elif mutation == "missing":
        plan["resource_changes"] = []
    elif mutation == "import":
        row["change"]["importing"] = {"id": "other:other"}
    elif mutation == "address":
        row["address"] = "aws_iam_role.other"
    elif mutation == "deferred":
        plan["deferred_changes"] = [{}]
    else:
        plan["resource_drift"] = [{}]
    with pytest.raises(ValueError):
        validate_plan(plan, [before], after, before)


def test_readback_allows_original_then_exact_desired_revision():
    before, after, _ = inputs()
    observations = iter([before, before, after])
    sleeps = []
    assert confirm_policy(lambda: next(observations), [before], after, sleep=sleeps.append)
    assert sleeps == [3, 3]


def test_readback_never_accepts_stale_policy_and_stops_at_bound():
    before, after, _ = inputs()
    observations, sleeps = [], []
    def observe():
        observations.append(True)
        return before
    assert not confirm_policy(observe, [before], after, sleep=sleeps.append, attempts=3)
    assert len(observations) == 3 and sleeps == [3, 3]


def test_readback_refuses_unreviewed_policy_immediately():
    before, after, _ = inputs()
    sleeps = []
    with pytest.raises(ValueError, match="unreviewed policy"):
        confirm_policy(lambda: {}, [before], after, sleep=sleeps.append)
    assert sleeps == []


def test_readback_does_not_hide_api_failure():
    before, after, _ = inputs()
    def observe():
        raise RuntimeError("inventory denied")
    with pytest.raises(RuntimeError, match="inventory denied"):
        confirm_policy(observe, [before], after, sleep=lambda _: None)


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_interrupted_receipt_transition_preserves_uncertainty(tmp_path, monkeypatch, operation):
    path = tmp_path / "receipt.json"
    previous = {"applyAttempted": True, "applied": None, "observedDesired": None}
    inventory.write_receipt(path, previous)
    def interrupt(*_):
        raise InterruptedError("cancelled")
    monkeypatch.setattr(inventory.os, operation, interrupt)
    with pytest.raises(InterruptedError):
        inventory.write_receipt(path, {"applied": True, "observedDesired": True})
    assert json.loads(path.read_text()) == previous


def test_complete_receipt_transition_replaces_only_after_write(tmp_path):
    path = tmp_path / "receipt.json"
    inventory.write_receipt(path, {"applied": None})
    inventory.write_receipt(path, {"applied": True, "observedDesired": True})
    assert json.loads(path.read_text()) == {"applied": True, "observedDesired": True}
    assert not path.with_name(path.name + ".pending").exists()


def test_canary_allowlist_is_the_latest_models_plus_shipped_sonnet_4_6():
    profiles = [arn for arn in CANARY_MODELS if ":inference-profile/" in arn]
    assert profiles == [
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-5-5",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-sonnet-4-6",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.openai.gpt-6.1-terra",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.anthropic.claude-opus-5-5",
        "arn:aws:bedrock:us-east-1:585192672263:inference-profile/us.openai.gpt-6.1-sol",
    ]
    # Sonnet 4.6 stays because it is the shipped default. Sonnet 4.5, Haiku, and GPT-5 are not granted.
    assert len(CANARY_MODELS) == 20 and not [
        arn for arn in CANARY_MODELS if "sonnet-4-5" in arn or "haiku" in arn or "gpt-5" in arn
    ]
    main = (SOURCE / "main.tf").read_text()
    assert all(f'"{arn}"' in main for arn in CANARY_MODELS)


def _canary_model_keys(main_tf: str) -> list[str]:
    import re

    return sorted(set(re.findall(r"foundation-model/([a-z0-9.-]+)\"", main_tf)))


def _readme_inventory_errors(readme: str, main_tf: str) -> list[str]:
    errors = []
    lower = readme.lower()
    for model_key in _canary_model_keys(main_tf):
        readable = model_key.replace("anthropic.", "").replace("openai.", "").replace("-", " ")
        if model_key not in lower and readable not in lower:
            errors.append(f"README omits canary model {model_key}")
    if "exact original policy" not in lower or "exact desired policy" not in lower:
        errors.append("README omits original or desired accepted revision")
    rerun_section = readme.split("After an interrupted apply", 1)[-1].split("There is no policy deletion", 1)[0].lower()
    if "three-model" not in rerun_section and "first three" not in rerun_section:
        errors.append("README rerun acceptance omits the intermediate three-model revision")
    return errors


def test_readme_documents_all_canary_models_and_accepted_revisions():
    readme = (SOURCE / "README.md").read_text(encoding="utf-8")
    main_tf = (SOURCE / "main.tf").read_text(encoding="utf-8")
    assert _readme_inventory_errors(readme, main_tf) == []
    without_opus = readme.replace("anthropic.claude-opus-5-5", "").replace("Claude Opus\n   5.5", "")
    assert _readme_inventory_errors(without_opus, main_tf) == ["README omits canary model anthropic.claude-opus-5-5"]
    without_intermediate = readme.replace("intermediate three-model revision", "prior revision").replace(
        "first three canary models", "earlier models")
    assert _readme_inventory_errors(without_intermediate, main_tf) == [
        "README rerun acceptance omits the intermediate three-model revision"
    ]


def test_canary_model_guardrail_snapshot_must_match():
    before = json.loads((SOURCE / "guardrails.before.json").read_text())
    for row in before["Statement"]:
        if row["Sid"] == "BedrockInvokeOnlyCanaryModel":
            row["NotResource"] = row["NotResource"][:-1]
    with pytest.raises(ValueError, match="canary model guardrail snapshot differs"):
        desired_policy(before, keys())
