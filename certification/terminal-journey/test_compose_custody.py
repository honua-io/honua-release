"""Compose isolation and managed key custody for both terminal journey modes."""
import json
import shutil
from pathlib import Path

import pytest

import live_driver
import local_fixture
from test_executor import LOCAL_TARGET
from transport import ExecutionError


LIVE_CUSTODY_INPUTS = {
    "HONUA_CANARY_AWS_ACCESS_KEY_ID": "ASIA0000000000000000",
    "HONUA_CANARY_AWS_SECRET_ACCESS_KEY": "test-live-access-secret",
    "HONUA_CANARY_AWS_SESSION_TOKEN": "test-live-session-token",
    "HONUA_AWS_KMS_KEY_RING_KEY_ARN": "arn:aws:kms:us-west-2:123456789012:key/33333333-3333-4333-8333-333333333333",
    "HONUA_AWS_KMS_CONNECTION_KEY_ARN": "arn:aws:kms:us-west-2:123456789012:key/44444444-4444-4444-8444-444444444444",
    "HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ID": "terminal-signing-v1",
    "HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN": "arn:aws:kms:us-east-2:123456789012:key/55555555-5555-4555-8555-555555555555",
}


@pytest.fixture
def isolated_compose_env(monkeypatch):
    for name in LIVE_CUSTODY_INPUTS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("HONUA_CANARY_STUDIO_AI_ENABLED", raising=False)
    monkeypatch.setenv("COMPOSE_PROFILES", "terminal-journey-test-kms")
    monkeypatch.setenv("AWS_ENDPOINT_URL_KMS", "http://ambient.invalid")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://ambient.invalid")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "ambient-access-id")
    return monkeypatch


@pytest.mark.parametrize("missing", [*LIVE_CUSTODY_INPUTS])
def test_journey_rejects_incomplete_live_custody_before_writing_fixture(isolated_compose_env, tmp_path, missing):
    for name, value in LIVE_CUSTODY_INPUTS.items():
        if name != missing:
            isolated_compose_env.setenv(name, value)
    with pytest.raises(ExecutionError, match=missing):
        live_driver._compose_for(LOCAL_TARGET, _manifest(), tmp_path)
    assert not list(tmp_path.iterdir())


def test_journey_rejects_live_proxy_without_any_aws_inputs(isolated_compose_env, tmp_path):
    isolated_compose_env.setenv("HONUA_CANARY_STUDIO_AI_ENABLED", "true")
    with pytest.raises(ExecutionError, match="HONUA_CANARY_AWS_SESSION_TOKEN"):
        local_fixture.compose_env(LOCAL_TARGET, tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("override", "message"), [
    ({"HONUA_AWS_KMS_KEY_RING_KEY_ARN": "alias/journey-wrap"}, "exact KMS key ARNs"),
    ({"HONUA_AWS_KMS_CONNECTION_KEY_ARN": LIVE_CUSTODY_INPUTS["HONUA_AWS_KMS_KEY_RING_KEY_ARN"]}, "distinct KMS keys"),
    ({"HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN": LIVE_CUSTODY_INPUTS["HONUA_AWS_KMS_KEY_RING_KEY_ARN"]}, "separate signing key"),
])
def test_journey_rejects_invalid_live_key_references(isolated_compose_env, override, message):
    for key, setting in {**LIVE_CUSTODY_INPUTS, **override}.items():
        isolated_compose_env.setenv(key, setting)
    with pytest.raises(ExecutionError, match=message):
        local_fixture._compose_custody_env()


def _manifest():
    return {"components": {"honua-server": {"image": "ghcr.io/honua-io/honua-server", "digest": "sha256:" + "1" * 64}}}


def _render_journey_project(workdir):
    if not shutil.which("docker"):
        pytest.skip("Docker Compose is needed to render the journey project")
    compose, _, image_ref = live_driver._compose_for(LOCAL_TARGET, _manifest(), workdir)
    rendered = compose._run("config", "--format", "json")
    assert rendered.returncode == 0, rendered.stderr
    services = json.loads(rendered.stdout)["services"]
    assert all(services[name]["image"] == image_ref for name in ("server", "replica"))
    return services


@pytest.mark.parametrize("mode", ["local", "live"])
def test_journey_compose_shares_postgres_and_managed_custody(isolated_compose_env, tmp_path, mode):
    historical = tmp_path / "old.env"
    historical.write_text("Security__ConnectionEncryption__MasterKey=obsolete\n", encoding="utf-8")
    isolated_compose_env.setenv("E2E_HISTORICAL_CANDIDATE_ENV_FILE", str(historical))
    if mode == "live":
        for name, value in LIVE_CUSTODY_INPUTS.items():
            isolated_compose_env.setenv(name, value)
        isolated_compose_env.setenv("HONUA_CANARY_STUDIO_AI_ENABLED", "true")
    services = _render_journey_project(tmp_path)
    server, replica = (services[name]["environment"] for name in ("server", "replica"))
    postgres = "ConnectionStrings__DefaultConnection"
    assert server[postgres] == replica[postgres] and server[postgres].startswith("Host=db;")
    assert "redis" not in services
    for env in (server, replica):
        assert "Security__ConnectionEncryption__MasterKey" not in env
        assert "ConnectionStrings__Redis" not in env
        assert env["Operations__SecretChannel__KeyRingProvider"] == "AwsKms"
    ring, saved = ("Operations__SecretChannel__AwsKmsKeyArn", "Operations__SecretChannel__AwsKmsConnectionKeyArn")
    assert (server[ring], server[saved]) == (replica[ring], replica[saved])
    assert server[ring] != server[saved]
    if mode == "live":
        _assert_live_custody(services, ring, saved)
    else:
        _assert_local_custody(services, ring, saved)


def _assert_live_custody(services, ring, saved):
    assert "kms" not in services
    for name in ("server", "replica"):
        env = services[name]["environment"]
        assert not env.get("AWS_ENDPOINT_URL_KMS")
        assert env["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] == "true"
        for setting in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "SESSION_TOKEN"):
            assert env["AWS_" + setting] == LIVE_CUSTODY_INPUTS["HONUA_CANARY_AWS_" + setting]
        assert env[ring] == LIVE_CUSTODY_INPUTS["HONUA_AWS_KMS_KEY_RING_KEY_ARN"]
        assert env[saved] == LIVE_CUSTODY_INPUTS["HONUA_AWS_KMS_CONNECTION_KEY_ARN"]
    env = services["server"]["environment"]
    assert env["StudioAiProxy__Enabled"] == "true"
    assert env["StudioAiProxy__TranscriptSigning__KeyId"] == LIVE_CUSTODY_INPUTS["HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ID"]
    assert env["StudioAiProxy__TranscriptSigning__KeyArn"] == LIVE_CUSTODY_INPUTS["HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN"]
    assert "HONUA_CANARY_TRANSCRIPT_SIGNING_SEED" not in env
    assert "StudioAiProxy__TranscriptSigning__PrivateKeyReference" not in env


def _assert_local_custody(services, ring, saved):
    kms = services["kms"]
    assert "AWS_ACCESS_KEY_ID" not in kms["environment"]
    assert "AWS_SECRET_ACCESS_KEY" not in kms["environment"]
    assert "AWS_SESSION_TOKEN" not in kms["environment"]
    mount, = kms["volumes"]
    assert Path(mount["source"]).resolve() == Path(__file__).resolve().parents[2] / "e2e/harness/kms-init.sh"
    assert mount["target"] == "/etc/localstack/init/ready.d/kms-init.sh" and mount["read_only"]
    server = services["server"]["environment"]
    assert server["StudioAiProxy__Enabled"] == "false"
    assert not server["StudioAiProxy__TranscriptSigning__KeyId"]
    assert not server["StudioAiProxy__TranscriptSigning__KeyArn"]
    for name in ("server", "replica"):
        service = services[name]
        env = service["environment"]
        assert service["depends_on"]["kms"]["condition"] == "service_healthy"
        assert env["AWS_ENDPOINT_URL_KMS"] == "http://kms:4566"
        assert env["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] == "false"
        assert env["AWS_ACCESS_KEY_ID"] == env["AWS_SECRET_ACCESS_KEY"] == "test"
        assert not env["AWS_SESSION_TOKEN"]
        for setting in (ring, saved):
            assert env[setting].startswith("arn:aws:kms:us-east-1:000000000000:key/")
            assert env[setting].split("/")[1] in " ".join(kms["healthcheck"]["test"])
