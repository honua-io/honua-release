"""Verify terminal-model transcript bytes and trusted signing keys."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey


TRANSCRIPT_V2 = {"schemaVersion": "honua.studio-ai.transcript.v2",
                 "canonicalization": "honua-canonical-json-v1",
                 "digestAlgorithm": "sha-256"}
TRANSCRIPT_ENVELOPE_FIELDS = {*TRANSCRIPT_V2, "signatureAlgorithm", "keyId", "canonicalTranscript",
                              "transcriptDigest", "signature"}
TRANSCRIPT_FIELDS = {*TRANSCRIPT_V2, "keyId", "actionId", "candidateId", "endpointIdentity", "expiresAt",
                     "issuedAt", "model", "provider", "providerEvents", "releaseId", "request", "requestedBy",
                     "runNonce", "selectedResponse", "tenantId", "terminalResultDigest"}
ML_DSA_65 = "ML-DSA-65"
ML_DSA_65_PUBLIC_KEY_BYTES = 1952
ML_DSA_65_SIGNATURE_BYTES = 3309


class CanaryError(RuntimeError):
    """Raised when the harness cannot produce trustworthy canary evidence.

    ModelFailure means the model failed. InfrastructureFailure means the cause is evidenced
    infrastructure: a transport error, a provider 5xx, or a driver crash. Any other CanaryError
    is undetermined and counts as a qualification failure.
    """

    def __init__(self, message: str):
        super().__init__(message)
        self.driver_response: dict[str, Any] | None = None


def strict_json(raw: str | bytes) -> Any:
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise CanaryError("duplicate JSON key in candidate evidence")
            result[key] = value
        return result

    def invalid(_value):
        raise CanaryError("nonstandard JSON number in candidate evidence")

    return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)


def decode_provenance(value: Any) -> bytes:
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, TypeError) as exc:
        raise CanaryError("candidate proxy provenance contains malformed base64") from exc
    if base64.b64encode(decoded).decode("ascii") != value:
        raise CanaryError("candidate proxy provenance contains noncanonical base64")
    return decoded


def validate_v2_transcript(signed: dict, transcript: dict, certification: dict) -> None:
    if (set(signed) != TRANSCRIPT_ENVELOPE_FIELDS or set(transcript) != TRANSCRIPT_FIELDS
            or signed.get("signatureAlgorithm") != ML_DSA_65
            or any(signed.get(field) != value or transcript.get(field) != value
                   for field, value in TRANSCRIPT_V2.items())
            or signed.get("keyId") != transcript.get("keyId")):
        raise CanaryError("candidate provenance must use the ML-DSA-65 v2 transcript schema")
    if (not isinstance(transcript["requestedBy"], str) or not transcript["requestedBy"].strip()
            or not isinstance(certification.get("tenantId"), str) or not certification["tenantId"].strip()):
        raise CanaryError("candidate provenance must bind the authenticated actor and requested tenant")


def transcript_key(manifest: dict, *, key_id: Any, algorithm: str) -> dict:
    keys = manifest.get("keys")
    if not isinstance(key_id, str) or not key_id.strip() or not isinstance(keys, list):
        raise CanaryError("candidate provenance signing key manifest is malformed")
    matches = [key for key in keys if isinstance(key, dict) and key.get("keyId") == key_id]
    if (len(matches) != 1 or matches[0].get("revoked", False) is not False
            or matches[0].get("algorithm") != algorithm):
        raise CanaryError("candidate provenance signing key is unknown, ambiguous, revoked or has the wrong algorithm")
    return matches[0]


def provenance_time(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except ValueError as exc:
        raise CanaryError("candidate provenance contains an invalid timestamp") from exc
    if parsed is None or parsed.tzinfo is None:
        raise CanaryError("candidate provenance timestamps require a timezone")
    return parsed


def validate_transcript_lifetime(transcript: dict, key: dict) -> None:
    now = datetime.now(timezone.utc)
    issued = provenance_time(transcript.get("issuedAt"))
    expires = provenance_time(transcript.get("expiresAt"))
    if not issued <= now <= expires or not timedelta(0) < expires - issued <= timedelta(hours=24):
        raise CanaryError("candidate proxy provenance envelope is expired, not yet valid or exceeds its lifetime")
    if ((key.get("notBefore") is not None and issued < provenance_time(key["notBefore"]))
            or (key.get("notAfter") is not None and now > provenance_time(key["notAfter"]))):
        raise CanaryError("candidate provenance signing key is outside its validity window")


def verify_transcript_signature(key: dict, *, transcript_bytes: bytes, signature: bytes) -> None:
    public_key = decode_provenance(key.get("publicKey"))
    if f"sha256:{hashlib.sha256(public_key).hexdigest()}" != key.get("fingerprint"):
        raise CanaryError("candidate signing-key fingerprint verification failed")
    algorithm = MLDSA65PublicKey if key["algorithm"] == ML_DSA_65 else Ed25519PublicKey
    if (algorithm is MLDSA65PublicKey and (len(public_key) != ML_DSA_65_PUBLIC_KEY_BYTES
                                         or len(signature) != ML_DSA_65_SIGNATURE_BYTES)):
        raise CanaryError("candidate ML-DSA-65 public key or signature has an invalid length")
    try:
        algorithm.from_public_bytes(public_key).verify(signature, transcript_bytes)
    except (ValueError, InvalidSignature) as exc:
        raise CanaryError("candidate transcript signature verification failed") from exc


def validate_transcript_payload(transcript: dict, *, request_body: dict, provider_events: list[dict]) -> None:
    # The signature covers the exact Server JSON bytes, including its HTML escaping.
    signed_request = decode_provenance(transcript.get("request"))
    signed_events = decode_provenance(transcript.get("providerEvents"))

    def normalize(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)

    if normalize(strict_json(signed_request)) != normalize(request_body):
        raise CanaryError("signed request bytes do not match the candidate request")
    if normalize(strict_json(signed_events)) != normalize(provider_events):
        raise CanaryError("signed provider events do not match the terminal SSE events")
    if decode_provenance(transcript.get("terminalResultDigest")) != hashlib.sha256(signed_events).digest():
        raise CanaryError("signed terminal-event digest verification failed")
