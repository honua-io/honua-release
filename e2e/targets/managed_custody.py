"""Managed secret custody contract used by AWS fresh-install qualification."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

from .base import ProvisionError

CUSTODY_VAR = "managed_key_custody"
CHART_CUSTODY_OUTPUT = "chart_managed_keys"
CHART_ENV_OUTPUT = "chart_config_env"
CHART_CUSTODY_SETTING = "security.managedKeys"
KEY_RING_ENV = "HONUA_AWS_KMS_KEY_RING_KEY_ARN"
CONNECTION_ENV = "HONUA_AWS_KMS_CONNECTION_KEY_ARN"
SIGNER_ID_ENV = "HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ID"
SIGNER_ARN_ENV = "HONUA_AWS_TRANSCRIPT_SIGNING_KEY_ARN"
_SIGNER_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_KEY_ARN = re.compile(
    r"arn:aws[a-z-]*:kms:[a-z0-9-]+:[0-9]{12}:key/"
    r"(?:[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|mrk-[0-9a-fA-F]{32})"
)


@dataclass(frozen=True)
class HistoricalCertificateInputs:
    declared: tuple[tuple[str, str], ...]

    def require_for_provision(self, target: str, required: tuple[str, ...]) -> None:
        missing = [env for env, var in self.declared if var in required and not os.environ.get(env, "").strip()]
        if missing:
            raise ProvisionError(
                f"{target}: the pinned root requires {', '.join(missing)} on a Redis-on cell (an "
                "operator-owned Secrets Manager secret holding the operation key-ring certificate; "
                "owner step in e2e/README.md)")

    def terraform_args(self) -> list[str]:
        return [f"-var={var}={os.environ[env].strip()}" for env, var in self.declared
                if os.environ.get(env, "").strip()]


@dataclass(frozen=True)
class AwsManagedCustody:
    key_ring: str
    connection: str

    @classmethod
    def from_environment(cls) -> AwsManagedCustody:
        key_ring, connection = (os.environ.get(key, "").strip() for key in (KEY_RING_ENV, CONNECTION_ENV))
        if not _KEY_ARN.fullmatch(key_ring) or not _KEY_ARN.fullmatch(connection):
            raise ProvisionError(f"{KEY_RING_ENV} and {CONNECTION_ENV} must both be exact KMS key ARNs")
        if key_ring.rpartition("/")[2].lower() == connection.rpartition("/")[2].lower():
            raise ProvisionError(f"{KEY_RING_ENV} and {CONNECTION_ENV} must identify distinct KMS keys")
        return cls(key_ring, connection)

    def terraform_arg(self) -> str:
        return f"-var={CUSTODY_VAR}=" + json.dumps(
            {"key_ring_key_arn": self.key_ring, "connection_key_arn": self.connection},
            separators=(",", ":"),
        )

    def chart_values(self) -> dict:
        return {
            "provider": "AwsKms",
            "aws": {"keyRingKeyArn": self.key_ring, "connectionKeyArn": self.connection},
        }

    def runtime_env(self) -> dict[str, str]:
        return {
            "Operations__SecretChannel__KeyRingProvider": "AwsKms",
            "Operations__SecretChannel__AwsKmsKeyArn": self.key_ring,
            "Operations__SecretChannel__AwsKmsConnectionKeyArn": self.connection,
        }


def aws_transcript_signing_key() -> dict[str, str] | None:
    """Read an optional, retained ML-DSA-65 signing key reference."""
    key_id, key_arn = (os.environ.get(key, "").strip() for key in (SIGNER_ID_ENV, SIGNER_ARN_ENV))
    if not key_id and not key_arn:
        return None
    if not _SIGNER_ID.fullmatch(key_id) or not _KEY_ARN.fullmatch(key_arn):
        raise ProvisionError(f"{SIGNER_ID_ENV} and {SIGNER_ARN_ENV} require a valid key ID and exact KMS key ARN")
    return {"key_id": key_id, "key_arn": key_arn}


def validate_eks_chart_custody(projection: object, env: dict[str, str]) -> dict:
    if any(key.lower() == "connectionstrings__redis" for key in env):
        raise ProvisionError(f"aws-eks: {CHART_ENV_OUTPUT} must not supply Redis configuration for managed custody")
    values = AwsManagedCustody.from_environment().chart_values()
    if projection != values:
        raise ProvisionError(f"aws-eks: {CHART_CUSTODY_OUTPUT} must match the approved KMS key pair")
    if any(key.lower().startswith(("operations__secretchannel__", "security__connectionencryption__")) for key in env):
        raise ProvisionError(f"aws-eks: managed custody must be supplied through {CHART_CUSTODY_OUTPUT}")
    return values
