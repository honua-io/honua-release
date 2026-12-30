"""Staged upload-session fake for the in-memory install of the live failure suite tests."""

from __future__ import annotations

import base64
import hashlib
import re
from typing import Any, Callable

from server_answer_shapes import problem
from tools.live_failure_fakes import World
from tools.live_failure_suite.s3_policy import DEFAULT_STORAGE_KEY_PREFIX

HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _expected_content_digest(payload: bytes) -> str:
    encoded = base64.b64encode(hashlib.sha256(payload).digest()).decode("ascii")
    return f"sha-256=:{encoded}:"


class FakeUploadSessions:
    """In-memory staged upload endpoints matching the server's S3-backed upload contract."""

    def __init__(
        self,
        world: World,
        answer: Callable[..., Any],
        guid: Callable[[str, int], str],
    ) -> None:
        self.world = world
        self._answer = answer
        self._guid = guid
        self.sessions: dict[str, dict[str, Any]] = {}
        self.by_idempotency_key: dict[str, str] = {}
        self.pending_cleanup: set[str] = set()
        self.key_prefix = DEFAULT_STORAGE_KEY_PREFIX
        self.outage_answer: Any = None
        self.retry_always_fails = False
        self.fault_seen = False
        self.deny_delay_attempts = 0
        self.complete_in_progress_responses = 0
        self.lose_complete_responses = 0
        self.leak_orphan_object = False
        self.leak_multipart_upload = False

    def create(self, options: dict[str, Any]) -> Any:
        headers = options.get("headers") or {}
        idempotency_key = str(headers.get("Idempotency-Key") or "").strip()
        payload = options.get("json")
        if not idempotency_key or not isinstance(payload, dict):
            return self._answer(400, problem(400))
        file_name = str(payload.get("fileName") or "").strip()
        media_type = str(payload.get("mediaType") or "").strip()
        size_bytes = payload.get("sizeBytes")
        sha256_hex = str(payload.get("sha256") or "")
        if (
            not file_name
            or not media_type
            or not isinstance(size_bytes, int)
            or isinstance(size_bytes, bool)
            or size_bytes <= 0
            or not HEX_SHA256_RE.fullmatch(sha256_hex)
        ):
            return self._answer(400, problem(400))
        if existing_id := self.by_idempotency_key.get(idempotency_key):
            existing = self.sessions[existing_id]
            return self._answer(200, {"sessionId": existing_id, "state": existing["state"]})
        session_id = self._guid("d", len(self.sessions) + 1)
        self.sessions[session_id] = {
            "sessionId": session_id,
            "state": "Uploading",
            "fileName": file_name,
            "mediaType": media_type,
            "sizeBytes": size_bytes,
            "sha256": sha256_hex.lower(),
            "parts": [],
        }
        self.by_idempotency_key[idempotency_key] = session_id
        return self._answer(201, {"sessionId": session_id, "state": "Uploading"})

    def upload_part(self, session_id: str, part_number: int, options: dict[str, Any]) -> Any:
        session = self.sessions.get(session_id)
        if session is None:
            return self._answer(404, problem(404))
        if session["state"] != "Uploading":
            return self._answer(409, {"title": "Upload session closed", "code": "upload.invalid_state"})
        data = options.get("data", b"")
        headers = options.get("headers") or {}
        if part_number < 1 or not isinstance(data, (bytes, bytearray)):
            return self._answer(400, problem(400))
        if headers.get("Content-Digest") != _expected_content_digest(bytes(data)):
            return self._answer(400, problem(400))
        if self._effective_s3_denied():
            self.fault_seen = True
            return self._storage_unavailable_answer(session_id)
        if self.retry_always_fails and self.fault_seen:
            return self._storage_unavailable_answer(session_id)
        key = f"{self._session_prefix(session_id)}part-{part_number}"
        self.world.s3_objects[key] = bytes(data)
        session["parts"].append(part_number)
        return self._answer(200, {"partNumber": part_number})

    def complete(self, session_id: str) -> Any:
        session = self.sessions.get(session_id)
        if session is None:
            return self._answer(404, problem(404))
        if session["state"] == "Completed":
            return self._answer(200, {"sessionId": session_id, "state": "Completed"})
        if session["state"] != "Uploading":
            return self._answer(409, {"title": "Upload session closed", "code": "upload.invalid_state"})
        if self.complete_in_progress_responses > 0:
            self.complete_in_progress_responses -= 1
            return self._answer(
                409,
                {"title": "Upload completion in progress", "code": "upload.completion_in_progress"},
            )
        if self.world.s3_denied or (self.retry_always_fails and self.fault_seen):
            return self._answer(503, {"code": "upload.storage_unavailable"}, {"Retry-After": "5"})
        prefix = self._session_prefix(session_id)
        self.world.s3_objects[f"{prefix}content-1"] = b"assembled"
        if self.leak_multipart_upload:
            self.world.s3_multipart_uploads[f"{prefix}content-1"] = "upload-leaked-1"
        session["state"] = "Completed"
        self.pending_cleanup.add(session_id)
        self.sweep_cleanup()
        if self.lose_complete_responses > 0:
            self.lose_complete_responses -= 1
            raise ConnectionError("connection reset after completion")
        return self._answer(200, {"sessionId": session_id, "state": "Completed"})

    def abort(self, session_id: str) -> Any:
        session = self.sessions.get(session_id)
        if session is None:
            return self._answer(404, problem(404))
        if session["state"] == "Completed":
            return self._answer(409, problem(409))
        session["state"] = "Aborted"
        self.pending_cleanup.add(session_id)
        self.sweep_cleanup()
        return self._answer(204)

    def sweep_cleanup(self) -> None:
        if self.world.s3_denied or not self.pending_cleanup:
            return
        for session_id in list(self.pending_cleanup):
            self._sweep_session(session_id)
            self.pending_cleanup.discard(session_id)

    def _sweep_session(self, session_id: str) -> None:
        prefix = self._session_prefix(session_id)
        completed = self.sessions.get(session_id, {}).get("state") == "Completed"
        if not self.leak_orphan_object:
            removable = [
                key for key in self.world.s3_objects
                if key.startswith(prefix) and not (completed and key.removeprefix(prefix).startswith("content"))
            ]
            for key in removable:
                del self.world.s3_objects[key]
        if not self.leak_multipart_upload:
            for key in [item for item in self.world.s3_multipart_uploads if item.startswith(prefix)]:
                del self.world.s3_multipart_uploads[key]

    def _effective_s3_denied(self) -> bool:
        if not self.world.s3_denied:
            return False
        if self.deny_delay_attempts > 0:
            self.deny_delay_attempts -= 1
            return False
        return True

    def _session_prefix(self, session_id: str) -> str:
        clean_id = session_id.replace("-", "")
        root = f"{self.key_prefix}/staged-uploads/" if self.key_prefix else "staged-uploads/"
        return f"{root}{clean_id}/"

    def _storage_unavailable_answer(self, session_id: str) -> Any:
        self.world.write_log(**{
            "@l": "Warning",
            "@mt": "Staged upload storage failed for session {SessionId}: {FailureType} (status {StatusCode}).",
            "SessionId": session_id,
            "FailureType": "AccessDenied",
            "StatusCode": 403,
            "EventId": {"Id": 5660},
        })
        if self.outage_answer is not None:
            return self.outage_answer
        return self._answer(
            503,
            {
                "title": "Upload storage unavailable",
                "code": "upload.storage_unavailable",
                "detail": "Staged upload storage is unavailable.",
            },
            {"Retry-After": "5"},
        )
