"""Contract checks for AWS Terraform, Helm and pre-serving managed key custody."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from test_aws_eks import GP_IMAGE, _outputs, cell  # noqa: F401
from test_cloud import (
    _CONNECTION,
    _Docker,
    _cell_admin_password,  # noqa: F401
    _iac_root_with,
    _migration_target,
    _serverless_env,
    _tf_vars,
)
import normal_cell_retirement
import run_cloud
from targets import aws_eks
from targets.base import Availability, ProvisionError
from targets.managed_custody import (
    AwsManagedCustody,
    CHART_CUSTODY_OUTPUT,
    CONNECTION_ENV,
    CUSTODY_VAR,
    KEY_RING_ENV,
    SIGNER_ARN_ENV,
    SIGNER_ID_ENV,
)
from targets.terraform_target import ecs, serverless


@pytest.fixture
def managed_custody(monkeypatch):
    key_prefix = "arn:aws:kms:us-east-1:111111111111:key/"
    custody = AwsManagedCustody(key_prefix + "00000000-0000-4000-8000-000000000001",
                               key_prefix + "00000000-0000-4000-8000-000000000002")
    monkeypatch.setenv(KEY_RING_ENV, custody.key_ring)
    monkeypatch.setenv(CONNECTION_ENV, custody.connection)
    return custody


@pytest.fixture(params=[
    (ecs, "aws", ()),
    (serverless, "aws-serverless", ("redis_enabled",)),
], ids=["ecs-without-redis-input", "lambda-with-false-only-input"])
def managed_target(request, monkeypatch, tmp_path):
    factory, root, legacy_vars = request.param
    _serverless_env(monkeypatch)
    monkeypatch.setenv("HONUA_ECS_IMAGE", "img")
    monkeypatch.setenv("HONUA_ECS_ARCHITECTURE", "x86_64")
    monkeypatch.setenv("HONUA_AWS_RUNNER_CIDR", "192.0.2.10/32")
    _iac_root_with(monkeypatch, tmp_path, root, CUSTODY_VAR, "transcript_signing",
                   "enable_bedrock_ai", "bedrock_ai_region", *legacy_vars)
    return factory(run_id="r1")


def test_managed_terraform_targets_pass_exact_keys_without_redis(managed_target, managed_custody):
    for destroy in (False, True):
        args = managed_target._vars(False, destroy=destroy)
        values = _tf_vars(args)
        assert json.loads(values[CUSTODY_VAR]) == {
            "key_ring_key_arn": managed_custody.key_ring, "connection_key_arn": managed_custody.connection}
        assert {"enable_redis", "redis_enabled"}.isdisjoint(values)
        assert not any(arg.startswith("-var-file=") or "key_ring_certificate" in arg for arg in args)


def _unexpected_provisioning(*args, **kwargs):
    pytest.fail("rejected topology reached provisioning or AWS prerequisites")


def test_managed_target_rejects_redis_before_credentials_or_cloud_fixtures(managed_target, monkeypatch):
    monkeypatch.setattr(managed_target, "availability", _unexpected_provisioning)
    monkeypatch.setattr(managed_target, "_tf", _unexpected_provisioning)
    monkeypatch.setattr(run_cloud, "_cloud_creds_present", _unexpected_provisioning)
    monkeypatch.setattr(run_cloud, "_mark_provision_attempt", _unexpected_provisioning)
    monkeypatch.setattr(run_cloud, "configure_tenant_fixture", _unexpected_provisioning)
    monkeypatch.setattr(run_cloud, "configure_transcript_signer", _unexpected_provisioning)
    state = run_cloud.provision_phase(managed_target, managed_target.name, require_real=False, redis_enabled=True)
    assert state["provisionAttempted"] is False
    assert state["report"]["status"] == "fail"
    assert "Redis is retired" in state["report"]["why"]


def test_managed_target_provision_rejects_redis_before_reading_other_inputs(managed_target, monkeypatch):
    monkeypatch.delenv(managed_target.spec.image_env)
    monkeypatch.setattr(managed_target, "_tf", _unexpected_provisioning)
    with pytest.raises(ProvisionError, match="Redis is retired"):
        managed_target.provision(redis_enabled=True)
    assert managed_target._workdir is None


def test_managed_target_refuses_historical_seed_signer_without_aws(managed_target, monkeypatch):
    monkeypatch.setenv("HONUA_ENABLE_BEDROCK_AI", "true")
    monkeypatch.setenv(run_cloud.TRANSCRIPT_SIGNER_SEED_ENV, "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")
    assert run_cloud.configure_transcript_signer(
        managed_target, f"{managed_target.name}/postgresql", run=_unexpected_provisioning) == run_cloud.MANAGED_TRANSCRIPT_CANARY
    assert run_cloud.TRANSCRIPT_SIGNER_SEED_ENV not in run_cloud.os.environ
    assert not hasattr(managed_target, "transcript_signing_secret")



_SIGNER = {
    "key_id": "retained-transcript-v2",
    "key_arn": "arn:aws:kms:us-east-1:111111111111:key/00000000-0000-4000-8000-000000000003",
}


@pytest.fixture
def bedrock_terraform_calls(managed_target, managed_custody, monkeypatch):
    monkeypatch.setenv("HONUA_ENABLE_BEDROCK_AI", "true")
    monkeypatch.delenv(SIGNER_ID_ENV, raising=False)
    monkeypatch.delenv(SIGNER_ARN_ENV, raising=False)
    calls = {}

    def terraform(root, command, *args, **kwargs):
        calls[command] = _tf_vars(args)
        return subprocess.CompletedProcess([], 0, "https://cell.example", "")

    monkeypatch.setattr(managed_target, "_tf", terraform)
    monkeypatch.setattr(managed_target, "_cell_dns_leftovers", lambda mode: None)
    monkeypatch.setattr(normal_cell_retirement, "retire",
                        lambda target, root, args, mode: calls.update(destroy=_tf_vars(args)))
    return calls


@pytest.mark.parametrize("signer", [None, _SIGNER], ids=["without-signer", "retained-signer"])
def test_managed_bedrock_applies_and_tears_down_with_optional_signer(
        managed_target, bedrock_terraform_calls, monkeypatch, signer):
    if signer:
        monkeypatch.setenv(SIGNER_ID_ENV, signer["key_id"])
        monkeypatch.setenv(SIGNER_ARN_ENV, signer["key_arn"])
    assert managed_target.provision() == "https://cell.example"
    # Teardown on a separate runner must reconstruct the same binding from the retained reference.
    managed_target._last_vars = None
    managed_target.teardown()
    for phase in ("apply", "destroy"):
        supplied = bedrock_terraform_calls[phase]
        assert supplied["enable_bedrock_ai"] == "true"
        assert json.loads(supplied.get("transcript_signing", "null")) == signer


@pytest.mark.parametrize("override", [{SIGNER_ID_ENV: ""}, {SIGNER_ARN_ENV: ""},
                                    {SIGNER_ARN_ENV: "arn:aws:kms:us-east-1:111111111111:alias/transcript"}])
def test_managed_bedrock_rejects_incomplete_or_mutable_signer(
        managed_target, bedrock_terraform_calls, monkeypatch, override):
    for key, value in {SIGNER_ID_ENV: _SIGNER["key_id"], SIGNER_ARN_ENV: _SIGNER["key_arn"], **override}.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(ProvisionError, match="exact KMS key ARN"):
        managed_target.provision()
    assert not bedrock_terraform_calls


@pytest.fixture
def managed_canary_handoff(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(run_cloud.E2E_DIR.parent / "tools")
    monkeypatch.setattr(run_cloud.cloud_journey, "EVIDENCE", tmp_path)
    monkeypatch.setattr(run_cloud.cloud_journey, "reset_prior_attempt", _unexpected_provisioning)
    return {"cell": "aws-ecs/postgresql", "transcriptSigner": run_cloud.MANAGED_TRANSCRIPT_CANARY,
            "endpoint": "https://cell.example"}


def test_managed_canary_requires_retained_signer_and_protected_pin(managed_canary_handoff, monkeypatch):
    for variable in (SIGNER_ID_ENV, SIGNER_ARN_ENV, "TERMINAL_MODEL_SIGNING_MANIFEST_SHA256"):
        monkeypatch.delenv(variable, raising=False)
    report = run_cloud.model_canary_phase(
        managed_canary_handoff, admin_key="k", lock_digest=None, run=_unexpected_provisioning)
    assert report["status"] == "fail"
    assert "requires a retained ML-DSA-65 key and protected manifest SHA-256" in report["why"]
    assert report["cells"][0]["cell"] == "aws-ecs/postgresql"


def test_managed_canary_refuses_historical_refusal_evidence(managed_canary_handoff, monkeypatch):
    monkeypatch.setenv(SIGNER_ID_ENV, _SIGNER["key_id"])
    monkeypatch.setenv(SIGNER_ARN_ENV, _SIGNER["key_arn"])
    monkeypatch.setenv("TERMINAL_MODEL_SIGNING_MANIFEST_SHA256", "a" * 64)
    directory = run_cloud.cloud_journey.cell_dir(managed_canary_handoff["cell"])
    directory.mkdir(parents=True)
    receipt = directory / "receipt-1.json"
    receipt.write_text(json.dumps({"status": "pass", "profile": "redis-off-serving-refusal",
                                   "executionOutcome": "expected-refusal", "functionalGpExecuted": False}))
    (directory / run_cloud.JOURNEY_NAME).write_text(json.dumps({"journeyAttempts": [{"receipt": str(receipt)}]}))
    report = run_cloud.model_canary_phase(
        managed_canary_handoff, admin_key="k", lock_digest=None, run=_unexpected_provisioning)
    assert report["status"] == "fail"
    assert "no completed PostgreSQL full-workflow receipt with GP proof" in report["why"]


def test_managed_split_phase_provision_uses_postgres_cell(managed_target, monkeypatch, tmp_path):
    cj = run_cloud.cloud_journey
    monkeypatch.setattr(cj, "EVIDENCE", tmp_path)
    monkeypatch.setattr(run_cloud, "REGISTRY", {managed_target.name: lambda **kwargs: managed_target})
    monkeypatch.setattr(managed_target, "availability", lambda: Availability(ok=False, reason="offline fixture"))
    calls = []
    monkeypatch.setattr(cj, "attempt", lambda cell, *args: calls.append(cell))
    expected = f"{managed_target.name}/postgresql"
    assert run_cloud.main(["--phase", "provision", "--target", managed_target.name, "--topology", "postgresql"]) == 0
    state = json.loads((cj.cell_dir(expected) / run_cloud.HANDOFF_NAME).read_text())
    assert state["cell"] == state["report"]["cell"] == expected
    assert calls == [expected]


def test_managed_split_phase_requires_postgres_topology_before_aws(managed_target, monkeypatch):
    monkeypatch.setattr(run_cloud, "REGISTRY", {managed_target.name: lambda **kwargs: managed_target})
    monkeypatch.setattr(managed_target, "availability", _unexpected_provisioning)
    with pytest.raises(SystemExit, match="Use --topology postgresql"):
        run_cloud.main(["--phase", "provision", "--target", managed_target.name])


def test_managed_teardown_does_not_delete_historical_signer(managed_target, monkeypatch, tmp_path):
    cj = run_cloud.cloud_journey
    monkeypatch.setattr(cj, "EVIDENCE", tmp_path / "evidence")
    monkeypatch.setattr(run_cloud, "REPORT_PATH", tmp_path / "report.json")
    monkeypatch.setattr(run_cloud, "REGISTRY", {managed_target.name: lambda **kwargs: managed_target})
    monkeypatch.setenv("HONUA_ENABLE_BEDROCK_AI", "true")
    monkeypatch.setenv("HONUA_CLOUD_TENANT_FIXTURE", "false")
    monkeypatch.delenv("HONUA_CLOUD_PROVISION_MARKER", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    forgotten = []
    monkeypatch.setattr(run_cloud, "forget_secret", forgotten.append)
    run_cloud.main(["--phase", "teardown", "--target", managed_target.name, "--topology", "postgresql"])
    assert forgotten == [run_cloud.app_key_secret_name(f"{managed_target.name}/postgresql")]


@pytest.mark.parametrize("invalid", ["", "arn:aws:kms:us-east-1:111111111111:alias/key", "reused"])
def test_managed_terraform_target_refuses_missing_alias_or_reused_key(invalid, managed_custody,
                                                                   monkeypatch, tmp_path):
    _serverless_env(monkeypatch)
    _iac_root_with(monkeypatch, tmp_path, "aws-serverless", CUSTODY_VAR)
    monkeypatch.setenv(CONNECTION_ENV, managed_custody.key_ring if invalid == "reused" else invalid)
    with pytest.raises(ProvisionError, match=CONNECTION_ENV):
        serverless(run_id="r1")._vars(False)


def test_managed_custody_rejects_regional_replicas_of_the_same_key(monkeypatch):
    key_id = "mrk-" + "1" * 32
    monkeypatch.setenv(KEY_RING_ENV, f"arn:aws:kms:us-east-1:111111111111:key/{key_id}")
    monkeypatch.setenv(CONNECTION_ENV, f"arn:aws:kms:us-west-2:111111111111:key/{key_id}")
    with pytest.raises(ProvisionError, match="distinct KMS keys"):
        AwsManagedCustody.from_environment()


@pytest.fixture
def managed_cell(cell, managed_custody, monkeypatch):
    monkeypatch.setenv("HONUA_GP_BATCH_IMAGE", GP_IMAGE)
    cell.chart("security:\n  managedKeys: {}\ngeoprocessing:\n  kubernetesJobs:\n    envFromServer: true\n")
    server_role = "arn:aws:iam::111111111111:role/server"
    worker_role = "arn:aws:iam::111111111111:role/worker"
    outputs = {
        CHART_CUSTODY_OUTPUT: managed_custody.chart_values(),
        aws_eks.CHART_ENV_OUTPUT: {},
        aws_eks.DB_OUTPUT: _CONNECTION,
        aws_eks.WORKLOAD_IDENTITY_OUTPUT: "irsa",
        aws_eks.NAMESPACE_OUTPUT: aws_eks.NAMESPACE,
        aws_eks.SERVER_SA_OUTPUT: aws_eks.SERVER_SERVICE_ACCOUNT,
        aws_eks.SERVER_ROLE_OUTPUT: server_role,
        aws_eks.SERVER_SA_ANNOTATIONS_OUTPUT: {aws_eks.IRSA_ANNOTATION: server_role},
        aws_eks.GP_JOB_NAMESPACE_OUTPUT: aws_eks.NAMESPACE,
        aws_eks.GP_JOB_SA_OUTPUT: aws_eks.GP_JOB_SERVICE_ACCOUNT,
        aws_eks.GP_JOB_ROLE_OUTPUT: worker_role,
        aws_eks.GP_JOB_SA_ANNOTATIONS_OUTPUT: {aws_eks.IRSA_ANNOTATION: worker_role},
    }
    cell.root(CUSTODY_VAR, "operation_key_ring_certificate_secret_arn", *aws_eks.REDIS_VARS,
              "enable_postgis", outputs=outputs)
    _outputs(cell, **outputs)
    return cell, managed_custody


def test_managed_eks_passes_exact_keys_and_role_bindings(managed_cell, monkeypatch):
    cell, custody = managed_cell
    assert not cell._uses_elasticache()
    for destroy in (False, True):
        args = cell._tf_vars(False, destroy=destroy)
        assert custody.terraform_arg() in args
        assert set(aws_eks.REDIS_VARS).isdisjoint(_tf_vars(args))
        assert not any("key_ring_certificate" in arg for arg in args)
    rendered = cell.chart_values(False)
    assert rendered["security"]["managedKeys"] == custody.chart_values()
    assert "redis" not in rendered
    assert not any(arg.startswith("redis.") for arg in cell._helm_command(False, Path("/chart")))
    assert rendered["serviceAccount"]["name"] == aws_eks.SERVER_SERVICE_ACCOUNT
    worker = rendered["geoprocessing"]["kubernetesJobs"]["serviceAccount"]
    assert worker["name"] == aws_eks.GP_JOB_SERVICE_ACCOUNT
    assert worker["annotations"] == {aws_eks.IRSA_ANNOTATION: cell._outputs[aws_eks.GP_JOB_ROLE_OUTPUT]}
    applied = []
    monkeypatch.setattr(cell, "_apply", applied.append)
    cell._install_runtime_secret(False)
    assert applied[-1]["stringData"] == {
        "ConnectionStrings__DefaultConnection": _CONNECTION,
        "HONUA_ADMIN_PASSWORD": cell._admin_password,
    }


def test_managed_eks_rejects_redis_across_provisioning_inputs(managed_cell):
    cell, _ = managed_cell
    for configure in (cell._tf_vars, cell.chart_values, cell._install_runtime_secret):
        with pytest.raises(ProvisionError, match="Redis is retired"):
            configure(True)


def test_managed_cell_rejects_redis_before_cloud_fixtures_or_provision_attempt(managed_cell, monkeypatch):
    cell, _ = managed_cell

    def unexpected(*args, **kwargs):
        pytest.fail("the rejected topology must never create fixtures or start provisioning")

    monkeypatch.setattr(cell, "availability", lambda: Availability(True, "test fixtures available"))
    monkeypatch.setattr(run_cloud, "_mark_provision_attempt", unexpected)
    monkeypatch.setattr(run_cloud, "configure_tenant_fixture", unexpected)
    monkeypatch.setattr(run_cloud, "configure_transcript_signer", unexpected)
    state = run_cloud.provision_phase(cell, "aws-eks", require_real=True, redis_enabled=True)
    assert state["provisionAttempted"] is False
    assert state["report"]["status"] == "fail"
    assert "Redis is retired" in state["report"]["why"]


def test_managed_cell_rejects_redis_when_called_directly(managed_cell, monkeypatch):
    cell, _ = managed_cell

    def unexpected(*args, **kwargs):
        pytest.fail("the rejected topology must never invoke Terraform")

    cell._workdir = None
    monkeypatch.setattr(cell, "_tf", unexpected)
    with pytest.raises(ProvisionError, match="Redis is retired"):
        cell.provision(redis_enabled=True)
    assert cell._workdir is None


@pytest.mark.parametrize(("output", "value", "message"), [
    (CHART_CUSTODY_OUTPUT, {"provider": "AwsKms"}, CHART_CUSTODY_OUTPUT),
    (aws_eks.CHART_ENV_OUTPUT, {"operations__secretchannel__keyringprovider": "VaultTransit"}, CHART_CUSTODY_OUTPUT),
    (aws_eks.CHART_ENV_OUTPUT, {"ConnectionStrings__Redis": "retired.invalid:6379"},
     "must not supply Redis configuration"),
    (aws_eks.GP_JOB_ROLE_OUTPUT, None, "requires a workload identity"),
    (aws_eks.GP_JOB_NAMESPACE_OUTPUT, "wrong", "binds its workload role"),
])
def test_managed_eks_rejects_custody_and_role_overrides(managed_cell, output, value, message):
    cell, _ = managed_cell
    cell._outputs[output] = value
    with pytest.raises(ProvisionError, match=message):
        cell.chart_values(False)


def test_managed_eks_requires_matching_root_and_chart_pins(managed_cell):
    cell, _ = managed_cell
    cell.chart("service: {}\n")
    with pytest.raises(ProvisionError, match="pinned Terraform root and Helm chart"):
        cell._tf_vars(False)


def test_managed_serverless_migration_passes_two_keys_and_temp_session(managed_custody, monkeypatch):
    target = _migration_target(monkeypatch, {"connection_string": _CONNECTION, "master_key": "old-key"})
    monkeypatch.setattr(target, "_root_declares", lambda var: var == CUSTODY_VAR)
    credentials = {"AWS_ACCESS_KEY_ID": "temporary-access-id", "AWS_SECRET_ACCESS_KEY": "temporary-access-secret",
                   "AWS_SESSION_TOKEN": "temporary-session-token"}
    for key, value in credentials.items():
        monkeypatch.setenv(key, value)
    docker = _Docker()
    assert target.migrate(redis_enabled=False, run=docker, probe=lambda _: 200, sleep=lambda _: None)["ready"]
    env, args = docker.envs[0], docker.calls[0]
    assert {key: env[key] for key in credentials} == credentials
    assert env["Operations__SecretChannel__KeyRingProvider"] == "AwsKms"
    assert env["Operations__SecretChannel__AwsKmsKeyArn"] == managed_custody.key_ring
    assert env["Operations__SecretChannel__AwsKmsConnectionKeyArn"] == managed_custody.connection
    assert "Security__ConnectionEncryption__MasterKey" not in env
    assert not any(value in " ".join(args) for value in (*credentials.values(), "old-key"))
    monkeypatch.delenv("AWS_SESSION_TOKEN")
    docker = _Docker()
    with pytest.raises(ProvisionError, match="temporary AWS session"):
        target.migrate(redis_enabled=False, run=docker, probe=lambda _: 200, sleep=lambda _: None)
    assert not docker.calls
