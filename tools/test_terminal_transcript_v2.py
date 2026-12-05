"""Exercise current Studio transcript verification through the candidate proxy client."""
from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json

from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
import pytest

import terminal_model_canary as canary
from terminal_transcript import TRANSCRIPT_V2


CERTIFICATION = {
    "actionId": "publish",
    "candidateId": "candidate",
    "releaseId": "release",
    "endpointIdentity": "https://cell.example",
    "runNonce": "isolated-op",
}
TEXT = "<road> µ"
MODEL = "us.anthropic.claude-sonnet-4-6"
MESSAGES = [{"role": "user", "content": TEXT}]
KEY_ID = "candidate-key"
TARGET_CELL = "aws-ecs/postgresql"
EVENTS = [
    ("message_start", {"type": "MessageStart", "provider": "bedrock", "model": MODEL}),
    ("text_delta", {"type": "TextDelta", "text": TEXT}),
    ("message_stop", {"type": "MessageStop", "promptTokens": 7, "completionTokens": 11}),
]


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _b64(value):
    return base64.b64encode(value).decode("ascii")


class SignedCandidate:
    def __init__(self):
        self.key = MLDSA65PrivateKey.generate()
        public = self.key.public_key().public_bytes_raw()
        self.manifest = {"requiredForCertification": True, "keys": [{
            "algorithm": "ML-DSA-65", "keyId": KEY_ID, "publicKey": _b64(public),
            "fingerprint": f"sha256:{hashlib.sha256(public).hexdigest()}",
        }]}
        self.issued = datetime.now(timezone.utc) - timedelta(minutes=1)
        self.edit_transcript = lambda value: None
        self.edit_envelope = lambda value: None
        self.advertise_provenance = True
        self.posts = 0

    def endpoint(self, **changes):
        config = canary.EndpointConfig(
            base_url="https://cell.example/api", model=MODEL, api_key="fixture-key",
            api_key_env="TERMINAL_MODEL_API_KEY", runtime=None, quantization=None,
            api_key_header="x-api-key", signing_key_id=KEY_ID,
            signing_manifest_sha256=hashlib.sha256(_json(self.manifest)).hexdigest(),
        )
        return replace(config, **changes)

    def _transcript(self, request):
        provider_events = _json([event for _, event in EVENTS])
        transcript = {
            **TRANSCRIPT_V2, **request["certification"], "keyId": KEY_ID, "model": MODEL,
            "provider": "bedrock", "issuedAt": self.issued.isoformat(),
            "expiresAt": (self.issued + timedelta(minutes=2)).isoformat(),
            "request": _b64(_json(request)), "providerEvents": _b64(provider_events),
            "terminalResultDigest": _b64(hashlib.sha256(provider_events).digest()),
            "requestedBy": "fixture-admin", "selectedResponse": TEXT,
        }
        self.edit_transcript(transcript)
        return _json(transcript)

    def _provenance(self, request):
        transcript = self._transcript(request)
        signed = {
            **TRANSCRIPT_V2, "keyId": KEY_ID, "signatureAlgorithm": "ML-DSA-65",
            "canonicalTranscript": _b64(transcript), "transcriptDigest": hashlib.sha256(transcript).hexdigest(),
            "signature": _b64(self.key.sign(transcript)),
        }
        self.edit_envelope(signed)
        return ("transcript_provenance", {"type": "TranscriptProvenance", "provenance": signed})

    def open(self, request, *, timeout):
        if request.get_method() == "GET":
            return io.BytesIO(_json({
                "providers": [{"provider": "bedrock", "kind": "bedrock", "configured": True}],
                "transcriptSigning": self.manifest,
            }))
        self.posts += 1
        assert request.get_header("X-honua-tenant") == "public"
        events = [*EVENTS]
        if self.advertise_provenance:
            events.append(self._provenance(json.loads(request.data)))
        return io.BytesIO(b"".join(f"event: {name}\ndata: ".encode() + _json(event) + b"\n\n"
                                 for name, event in events))


@pytest.fixture
def candidate(monkeypatch):
    fixture = SignedCandidate()
    monkeypatch.setattr(canary.CandidateProxyClient, "_open", staticmethod(fixture.open))
    return fixture


def test_v2_proxy_accepts_native_signature_and_refuses_replayed_transcript(candidate):
    client = canary.CandidateProxyClient(candidate.endpoint())
    text, usage, _, evidence = client.complete(MESSAGES, CERTIFICATION)
    assert text == TEXT
    assert usage["total_tokens"] == 18
    assert evidence["keyId"] == KEY_ID and evidence["provider"] == "bedrock"
    with pytest.raises(canary.CanaryError, match="replay"):
        client.complete(MESSAGES, CERTIFICATION)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("schemaVersion", "honua.studio-ai.transcript.v1", "v2 transcript schema"),
    ("requestedBy", "", "authenticated actor"),
    ("tenantId", "other", "binding does not match"),
    ("runNonce", "other", "binding does not match"),
    ("expiresAt", "2001-01-01T00:00:00Z", "expired"),
    ("expiresAt", "2050-01-01T00:00:00Z", "lifetime"),
    ("selectedResponse", "substituted", "selected response"),
    ("request", _b64(b"{}"), "signed request bytes"),
    ("providerEvents", _b64(b"[]"), "signed provider events"),
    ("terminalResultDigest", _b64(bytes(32)), "terminal-event digest"),
])
def test_v2_proxy_refuses_correctly_signed_but_wrong_claims(candidate, field, value, reason):
    candidate.edit_transcript = lambda body: body.update({field: value})
    client = canary.CandidateProxyClient(candidate.endpoint())
    with pytest.raises(canary.CanaryError, match=reason):
        client.complete(MESSAGES, CERTIFICATION)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("signatureAlgorithm", "Ed25519", "v2 transcript schema"),
    ("transcriptDigest", "0" * 64, "transcript digest verification"),
    ("signature", _b64(bytes(64)), "invalid length"),
    ("signature", _b64(bytes(3309)), "signature verification"),
])
def test_v2_proxy_refuses_tampered_envelope(candidate, field, value, reason):
    candidate.edit_envelope = lambda body: body.update({field: value})
    client = canary.CandidateProxyClient(candidate.endpoint())
    with pytest.raises(canary.CanaryError, match=reason):
        client.complete(MESSAGES, CERTIFICATION)


@pytest.mark.parametrize(("field", "value", "reason"), [
    ("algorithm", "Ed25519", "wrong algorithm"),
    ("keyId", "unexpected", "unknown"),
    ("revoked", True, "revoked"),
    ("fingerprint", "sha256:" + "0" * 64, "fingerprint"),
])
def test_v2_proxy_refuses_wrong_trust_entry(candidate, field, value, reason):
    candidate.manifest["keys"][0][field] = value
    client = canary.CandidateProxyClient(candidate.endpoint())
    with pytest.raises(canary.CanaryError, match=reason):
        client.complete(MESSAGES, CERTIFICATION)


def test_v2_proxy_refuses_untrusted_manifest_without_calling_the_model(candidate):
    config = candidate.endpoint(signing_manifest_sha256="0" * 64)
    with pytest.raises(canary.CanaryError, match="platform-controlled digest"):
        canary.CandidateProxyClient(config).complete(MESSAGES, CERTIFICATION)
    assert candidate.posts == 0


def test_v2_proxy_refuses_unsigned_response(candidate):
    candidate.advertise_provenance = False
    with pytest.raises(canary.CanaryError, match="unique terminal signed provenance"):
        canary.CandidateProxyClient(candidate.endpoint()).complete(MESSAGES, CERTIFICATION)


@pytest.fixture
def completed_postgres():
    return {
        "status": "pass", "profile": "full-workflow", "executionOutcome": "completed",
        "functionalGpExecuted": True, "target": {"id": TARGET_CELL},
        "jobProof": {"store": "postgresql", "terminalState": "succeeded",
                     "outputSha256": "sha256:" + "a" * 64, "jobId": "fixture-job"},
        "stages": [{"stage": "bounded-gp", "jobId": "fixture-job", "status": "pass"}],
    }


@pytest.fixture
def journey():
    return canary.load_journey(canary.DEFAULT_JOURNEY)


def test_v2_admits_completed_postgres_gp_evidence(completed_postgres, journey):
    assert canary.is_completed_postgres_receipt(completed_postgres, TARGET_CELL, journey)


@pytest.mark.parametrize("change", [
    {"profile": "redis-off-serving-refusal"},
    {"executionOutcome": "expected-refusal"},
    {"functionalGpExecuted": False},
    {"target": {"id": "aws-ecs/redis-off"}},
    {"stages": [{"stage": "bounded-gp", "jobId": "different-job", "status": "pass"}]},
    {"stages": [{"stage": "connect-service", "jobId": "fixture-job", "status": "pass"}]},
    {"stages": [{"stage": {}, "jobId": "fixture-job", "status": "pass"}]},
    {"stages": [{"stage": "bounded-gp", "jobId": "fixture-job", "status": "pass", "topologyRefusal": {}}]},
    {"jobProof": {"store": "redis", "terminalState": "succeeded",
                  "outputSha256": "sha256:" + "a" * 64, "jobId": "fixture-job"}},
])
def test_v2_refuses_refusal_or_unbound_gp_proof(completed_postgres, change, journey):
    assert not canary.is_completed_postgres_receipt({**completed_postgres, **change}, TARGET_CELL, journey)
