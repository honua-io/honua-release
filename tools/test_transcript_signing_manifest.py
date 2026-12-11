"""The trusted manifest digest is derived only from the managed ML-DSA-65 signing key."""
import base64
import hashlib
import json

import pytest

from transcript_signing_manifest import ManifestError, main, manifest_digest, manifest_from_kms

ARN = "arn:aws:kms:us-west-2:111122223333:key/00000000-0000-4000-8000-000000000003"
RAW = bytes(range(256)) * 7 + bytes(160)


def spki(raw=RAW, oid="0609608648016503040312"):
    algorithm = bytes.fromhex("30" + f"{len(bytes.fromhex(oid)):02x}" + oid)
    bits = b"\x03\x82" + (len(raw) + 1).to_bytes(2, "big") + b"\x00" + raw
    body = algorithm + bits
    return b"\x30\x82" + len(body).to_bytes(2, "big") + body


def response(**changes):
    value = {"KeyId": ARN, "KeySpec": "ML_DSA_65", "KeyUsage": "SIGN_VERIFY",
             "SigningAlgorithms": ["ML_DSA_SHAKE_256"], "PublicKey": base64.b64encode(spki()).decode()}
    return {**value, **changes}


def test_manifest_matches_the_server_shape():
    assert manifest_from_kms(response(), ARN, "studio-2026-12") == {"requiredForCertification": True, "keys": [{
        "keyId": "studio-2026-12", "algorithm": "ML-DSA-65", "publicKey": base64.b64encode(RAW).decode(),
        "fingerprint": "sha256:" + hashlib.sha256(RAW).hexdigest(), "revoked": False}]}


@pytest.mark.parametrize("changes", [
    {"KeyId": ARN[:-1] + "4"}, {"KeySpec": "ECC_NIST_P256"}, {"KeyUsage": "ENCRYPT_DECRYPT"},
    {"SigningAlgorithms": []}, {"PublicKey": base64.b64encode(spki(RAW[:-1])).decode()},
    {"PublicKey": base64.b64encode(spki(oid="0609608648016503040311")).decode()},
    {"PublicKey": base64.b64encode(spki() + b"\x00").decode()},
])
def test_other_keys_are_refused(changes):
    with pytest.raises(ManifestError):
        manifest_from_kms(response(**changes), ARN, "studio-2026-12")


def test_cli_accepts_only_the_derived_digest(tmp_path, capsys):
    path = tmp_path / "kms.json"
    path.write_text(json.dumps(response()))
    digest = manifest_digest(manifest_from_kms(response(), ARN, "studio-2026-12"))
    argv = ["--kms-response", str(path), "--key-arn", ARN, "--key-id", "studio-2026-12"]
    assert main([*argv, "--expected", digest.upper()]) == 0
    assert main([*argv, "--expected", "ab" * 32]) == 1
    assert digest in capsys.readouterr().err
