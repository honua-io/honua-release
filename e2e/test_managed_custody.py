"""Contract checks for AWS Terraform, Helm and pre-serving managed key custody."""
from __future__ import annotations

import json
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
import run_cloud
from targets import aws_eks
from targets.base import Availability, ProvisionError
from targets.managed_custody import AwsManagedCustody, CHART_CUSTODY_OUTPUT, CONNECTION_ENV, CUSTODY_VAR, KEY_RING_ENV
from targets.terraform_target import ecs, serverless


@pytest.fixture
def managed_custody(monkeypatch):
    key_prefix = "arn:aws:kms:us-east-1:111111111111:key/"
    custody = AwsManagedCustody(key_prefix + "00000000-0000-4000-8000-000000000001",
                               key_prefix + "00000000-0000-4000-8000-000000000002")
    monkeypatch.setenv(KEY_RING_ENV, custody.key_ring)
    monkeypatch.setenv(CONNECTION_ENV, custody.connection)
    return custody


@pytest.mark.parametrize(("factory", "root"), [(ecs, "aws"), (serverless, "aws-serverless")])
@pytest.mark.parametrize("redis_enabled", [True, False])
def test_managed_terraform_targets_pass_both_exact_keys(factory, root, redis_enabled, managed_custody,
                                                       monkeypatch, tmp_path):
    _serverless_env(monkeypatch)
    monkeypatch.setenv("HONUA_ECS_IMAGE", "img")
    monkeypatch.setenv("HONUA_ECS_ARCHITECTURE", "x86_64")
    monkeypatch.setenv("HONUA_AWS_RUNNER_CIDR", "192.0.2.10/32")
    _iac_root_with(monkeypatch, tmp_path, root, CUSTODY_VAR, "honua_connection_encryption_master_key",
                   "operation_key_ring_certificate_secret_arn")
    for destroy in (False, True):
        args = factory(run_id="r1")._vars(redis_enabled, destroy=destroy)
        assert json.loads(_tf_vars(args)[CUSTODY_VAR]) == {
            "key_ring_key_arn": managed_custody.key_ring, "connection_key_arn": managed_custody.connection}
        assert not any(arg.startswith("-var-file=") or "key_ring_certificate" in arg for arg in args)


@pytest.mark.parametrize("invalid", ["", "arn:aws:kms:us-east-1:111111111111:alias/key", "reused"])
def test_managed_terraform_target_refuses_missing_alias_or_reused_key(invalid, managed_custody,
                                                                   monkeypatch, tmp_path):
    _serverless_env(monkeypatch)
    _iac_root_with(monkeypatch, tmp_path, "aws-serverless", CUSTODY_VAR)
    monkeypatch.setenv(CONNECTION_ENV, managed_custody.key_ring if invalid == "reused" else invalid)
    with pytest.raises(ProvisionError, match=CONNECTION_ENV):
        serverless(run_id="r1")._vars(False)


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
