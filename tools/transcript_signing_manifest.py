#!/usr/bin/env python3
"""Derive the trusted transcript-signing manifest digest from the managed KMS signing key."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path
import sys

ML_DSA_65_OID = bytes.fromhex("0609608648016503040312")
ML_DSA_65_PUBLIC_KEY_SIZE = 1952


class ManifestError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ManifestError(message)


def der_element(data: bytes, offset: int, tag: int) -> tuple[bytes, int]:
    require(offset + 2 <= len(data) and data[offset] == tag, f"expected DER tag 0x{tag:02x}")
    length, cursor = data[offset + 1], offset + 2
    if length & 0x80:
        count = length & 0x7F
        require(0 < count <= 4 and cursor + count <= len(data), "invalid DER length")
        length, cursor = int.from_bytes(data[cursor:cursor + count], "big"), cursor + count
    require(cursor + length <= len(data), "truncated DER element")
    return data[cursor:cursor + length], cursor + length


def ml_dsa_65_public_key(spki: bytes) -> bytes:
    body, end = der_element(spki, 0, 0x30)
    require(end == len(spki), "trailing bytes after SubjectPublicKeyInfo")
    algorithm, cursor = der_element(body, 0, 0x30)
    require(algorithm == ML_DSA_65_OID, "public key algorithm must be ML-DSA-65 without parameters")
    bits, cursor = der_element(body, cursor, 0x03)
    require(cursor == len(body), "unexpected SubjectPublicKeyInfo fields")
    require(bits[:1] == b"\x00" and len(bits) - 1 == ML_DSA_65_PUBLIC_KEY_SIZE, "invalid ML-DSA-65 public key")
    return bits[1:]


def manifest_from_kms(response: dict, key_arn: str, key_id: str) -> dict:
    require(response.get("KeyId") == key_arn, "KMS answered for a different key")
    require(response.get("KeySpec") == "ML_DSA_65" and response.get("KeyUsage") == "SIGN_VERIFY",
            "the managed signing key must be an ML-DSA-65 signing key")
    require("ML_DSA_SHAKE_256" in (response.get("SigningAlgorithms") or []), "ML_DSA_SHAKE_256 signing required")
    public_key = ml_dsa_65_public_key(base64.b64decode(response["PublicKey"], validate=True))
    return {"requiredForCertification": True, "keys": [{
        "keyId": key_id,
        "algorithm": "ML-DSA-65",
        "publicKey": base64.b64encode(public_key).decode("ascii"),
        "fingerprint": "sha256:" + hashlib.sha256(public_key).hexdigest(),
        "revoked": False,
    }]}


def manifest_digest(manifest: dict) -> str:
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kms-response", type=Path, required=True, help="JSON from kms get-public-key")
    parser.add_argument("--key-arn", required=True)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--expected", default="", help="platform-controlled manifest SHA-256")
    args = parser.parse_args(argv)
    try:
        digest = manifest_digest(manifest_from_kms(json.loads(args.kms_response.read_text()), args.key_arn, args.key_id))
    except (ManifestError, KeyError, ValueError) as exc:
        print(f"::error::cannot derive the transcript-signing manifest: {exc}", file=sys.stderr)
        return 1
    if digest != args.expected.lower():
        print(f"::error::TERMINAL_MODEL_SIGNING_MANIFEST_SHA256 does not match the managed signing key; "
              f"the key's manifest digest is {digest}", file=sys.stderr)
        return 1
    print(f"transcript-signing manifest digest matches the managed signing key: {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
