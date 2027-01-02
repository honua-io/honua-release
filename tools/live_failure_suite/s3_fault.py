"""Denies the install's task role access to its S3 bucket and verifies detection, retryability, recovery and cleanup."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import datetime as dt
import hashlib
from http import HTTPStatus
import json
from typing import Any, ClassVar

from launch_stack_aws import AwsCommandError

from .assertions import REDACTION_PATTERNS
from .gate_stack import as_utc
from .procedures import Procedure, check
from .s3_policy import (
    S3_DENIED_ACTIONS,
    StorageTarget,
    build_s3_deny_policy,
    resolve_storage_target,
    strip_s3_deny_policy,
)
from .service_api import NOT_FOUND, UPLOAD_SESSIONS_PATH, ServiceError
from .waiting import StepTimeout

OBJECT_STORAGE_RULE = "object-storage-unreachable"
STORAGE_UNAVAILABLE_CODE = "upload.storage_unavailable"
COMPLETION_IN_PROGRESS_CODE = "upload.completion_in_progress"
DENY_PROPAGATION_LIMIT_SECONDS = 60.0
DETECTION_LIMIT_SECONDS = 180.0
ORPHAN_CLEANUP_LIMIT_SECONDS = 180.0
REFUSAL_WINDOW_PADDING_SECONDS = 30.0
PART_PAYLOAD = b'{"type":"FeatureCollection","features":[]}\n'
PART_SHA256_HEX = hashlib.sha256(PART_PAYLOAD).hexdigest()
PART_CONTENT_DIGEST = f"sha-256=:{base64.b64encode(hashlib.sha256(PART_PAYLOAD).digest()).decode('ascii')}:"


def _positive_retry_after(value: str) -> int | None:
    stripped = value.strip()
    if stripped.isdigit() and int(stripped) > 0:
        return int(stripped)
    return None


def _leaks_storage_details(body: str, bucket: str) -> bool:
    if bucket and bucket in body:
        return True
    return any(pattern.search(body) for pattern in REDACTION_PATTERNS)


def _response_code(body: str) -> str:
    if not body:
        return ""
    try:
        payload = json.loads(body)
    except ValueError:
        return ""
    return str(payload.get("code") or "") if isinstance(payload, dict) else ""


def _assess_storage_error(error: ServiceError, bucket: str) -> tuple[bool, str]:
    problems: list[str] = []
    if error.status != HTTPStatus.SERVICE_UNAVAILABLE:
        problems.append(f"expected HTTP 503, got {error.status}")
    retry_after = _positive_retry_after(error.retry_after)
    if retry_after is None:
        problems.append("missing positive Retry-After header")
    if _leaks_storage_details(error.body, bucket):
        problems.append("error response leaked storage bucket, ARN or account detail")
    code = _response_code(error.body)
    if code != STORAGE_UNAVAILABLE_CODE:
        problems.append(f"expected error code {STORAGE_UNAVAILABLE_CODE!r}, got {code or '(missing)'!r}")
    if problems:
        return False, "storage_error_retryable: " + "; ".join(problems)
    return True, f"HTTP 503 with Retry-After={retry_after}s and no leaked storage details"


def _is_retryable_upload_error(error: ServiceError) -> bool:
    if error.is_transient:
        return True
    return error.status == HTTPStatus.CONFLICT and _response_code(error.body) == COMPLETION_IN_PROGRESS_CODE


def _session_prefix(key_prefix: str, session_id: str) -> str:
    clean_id = session_id.replace("-", "")
    root = f"{key_prefix}/staged-uploads/" if key_prefix else "staged-uploads/"
    return f"{root}{clean_id}/"


def _shifted_utc(timestamp: str, seconds: float) -> str:
    return (as_utc(timestamp) + dt.timedelta(seconds=seconds)).isoformat()


@dataclass
class S3AccessDenied(Procedure):
    minimum_seconds: ClassVar[float] = 600.0
    quiet_inbox_seconds: ClassVar[float] = 90.0

    target: StorageTarget | None = None
    partition: str = "aws"
    prior_policy: dict[str, Any] | None = None
    policy_applied: bool = False
    deny_started_utc: str = ""
    deny_ended_utc: str = ""
    orphan_session_id: str = ""
    retry_session_id: str = ""
    pre_deny_sessions: list[str] = field(default_factory=list)
    aborted_sessions: set[str] = field(default_factory=set)
    deny_attempts: int = 0
    fault_observed: bool = False
    alert_detected: bool = False
    retryable_ok: bool = False
    retryable_detail: str = "storage error was not exercised"
    retry_part_uploaded: bool = False
    retry_succeeded: bool = False
    orphans_remaining: int = -1

    def prepare(self) -> None:
        installation = self.harness.stack.installation
        self.partition = installation.stack_id.split(":")[1]
        self.target = resolve_storage_target(installation.resources, installation.stack_id)
        self.prior_policy = self._read_prior_policy()
        self.orphan_session_id = self._create_session("orphan")
        self._upload_part(self.orphan_session_id)
        self._require_staged_part_visible(self.orphan_session_id)

    def inject(self) -> None:
        if self.target is None:
            raise RuntimeError("S3 storage target was not prepared")
        deny_policy = build_s3_deny_policy(self.target, self.prior_policy, self.partition)
        self.deny_started_utc = self.harness.clock.moment().utc
        try:
            self.policy_applied = True
            self.session.start_fault(lambda: self._put_policy(deny_policy))
            self._exercise_denied_upload()
            self._abort_during_fault()
            self._wait_for_storage_alert()
        finally:
            try:
                self._restore_policy()
            finally:
                self.deny_ended_utc = _shifted_utc(
                    self.harness.clock.moment().utc,
                    REFUSAL_WINDOW_PADDING_SECONDS,
                )

    def confirm_fault(self) -> None:
        if not self.fault_observed:
            raise RuntimeError("S3 access denial did not block the staged upload write")
        if not self.alert_detected:
            raise RuntimeError(f"ops inbox did not report '{OBJECT_STORAGE_RULE}' during S3 denial")

    def restored(self) -> bool:
        if self.harness.stack.health_problems() or self.harness.inbox.has_open_rule(OBJECT_STORAGE_RULE):
            return False
        if not self.retry_succeeded:
            self._attempt_retry_upload()
        return self.retry_succeeded

    def gather_evidence(self) -> None:
        for session_id in (self.orphan_session_id, *self.pre_deny_sessions):
            if session_id and session_id not in self.aborted_sessions:
                self._abort_session(session_id)
        try:
            self.session.watch_until(
                self._orphans_cleared,
                (ORPHAN_CLEANUP_LIMIT_SECONDS, "staged upload orphans to be cleaned up"),
            )
        except StepTimeout:
            self.orphans_remaining = self._count_orphans()

    def checks(self) -> dict[str, dict[str, Any]]:
        return {
            "storage_error_retryable": check(self.retryable_ok, self.retryable_detail),
            "retry_upload_succeeded": check(
                self.retry_succeeded,
                "staged upload part retry and completion succeeded after S3 access returned"
                if self.retry_succeeded
                else "staged upload retry did not complete after S3 access returned",
            ),
            "no_storage_orphans": check(
                self.orphans_remaining == 0,
                "0 orphan objects or multipart uploads remain"
                if self.orphans_remaining == 0
                else f"no_storage_orphans: {self.orphans_remaining} orphan objects or multipart uploads remain",
            ),
        }

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        return {"failed_upload_session": (self.retry_session_id,) if self.retry_session_id else ()}

    def logged_requests(self) -> tuple[str, ...]:
        return (self.retry_session_id,) if self.retry_session_id else ()

    def expected_refusal_windows(self) -> tuple[tuple[tuple[str, str], frozenset[str]], ...]:
        if not self.deny_started_utc:
            return ()
        ended = self.deny_ended_utc or _shifted_utc(
            self.harness.clock.moment().utc,
            REFUSAL_WINDOW_PADDING_SECONDS,
        )
        return (((self.deny_started_utc, ended), frozenset(S3_DENIED_ACTIONS)),)

    def clean_up(self) -> None:
        problems: list[str] = []
        try:
            self._restore_policy()
        except Exception as error:  # noqa: BLE001
            problems.append(f"bucket policy restore failed: {error}")
        pending_abort = [self.orphan_session_id, *self.pre_deny_sessions]
        if not self.retry_succeeded:
            pending_abort.append(self.retry_session_id)
        for session_id in pending_abort:
            if problem := self._try_abort_session(session_id):
                problems.append(problem)
        if problems:
            raise RuntimeError("; ".join(problems))

    def _try_abort_session(self, session_id: str) -> str:
        if not session_id or session_id in self.aborted_sessions:
            return ""
        try:
            self._abort_session(session_id)
        except Exception as error:  # noqa: BLE001
            return f"session {session_id} abort failed: {error}"
        return ""

    def _read_prior_policy(self) -> dict[str, Any] | None:
        assert self.target is not None
        try:
            raw = self.harness.aws("s3api", "get-bucket-policy", "--bucket", self.target.bucket).get("Policy")
        except AwsCommandError as error:
            if error.error_code == "NoSuchBucketPolicy":
                return None
            raise
        return strip_s3_deny_policy(json.loads(raw)) if raw else None

    def _put_policy(self, policy: dict[str, Any]) -> None:
        assert self.target is not None
        self.harness.aws("s3api", "put-bucket-policy", "--bucket", self.target.bucket, "--policy", json.dumps(policy))

    def _restore_policy(self) -> None:
        if not self.policy_applied or self.target is None:
            return
        if self.prior_policy is None:
            self.harness.aws("s3api", "delete-bucket-policy", "--bucket", self.target.bucket)
        else:
            self._put_policy(self.prior_policy)
        self.policy_applied = False

    def _create_session(self, label: str) -> str:
        key = f"gate-s3-{self.context.client_token}-{label}"
        created = self.harness.api.request(
            "POST",
            UPLOAD_SESSIONS_PATH,
            headers={"Idempotency-Key": key},
            json={
                "fileName": f"{key}.geojson",
                "mediaType": "application/geo+json",
                "sizeBytes": len(PART_PAYLOAD),
                "sha256": PART_SHA256_HEX,
            },
        )
        session_id = str(created.get("sessionId") or "")
        if not session_id:
            raise ServiceError("upload session creation returned no sessionId")
        return session_id

    def _upload_part(self, session_id: str) -> None:
        self.harness.api.request(
            "PUT",
            f"{UPLOAD_SESSIONS_PATH}/{session_id}/parts/1",
            data=PART_PAYLOAD,
            headers={"Content-Type": "application/octet-stream", "Content-Digest": PART_CONTENT_DIGEST},
        )

    def _complete_session(self, session_id: str) -> None:
        self.harness.api.request("POST", f"{UPLOAD_SESSIONS_PATH}/{session_id}/complete")

    def _abort_session(self, session_id: str) -> None:
        try:
            self.harness.api.request("DELETE", f"{UPLOAD_SESSIONS_PATH}/{session_id}")
        except ServiceError as error:
            if error.status not in (NOT_FOUND, HTTPStatus.CONFLICT):
                raise
        self.aborted_sessions.add(session_id)

    def _require_staged_part_visible(self, session_id: str) -> None:
        objects, _uploads, prefix = self._session_artifacts(session_id)
        if not objects:
            raise RuntimeError(f"staged upload part was not visible under prefix '{prefix}'")

    def _exercise_denied_upload(self) -> None:
        try:
            self.session.watch_until(
                self._try_denied_upload,
                (DENY_PROPAGATION_LIMIT_SECONDS, "S3 access denial to take effect"),
            )
        except StepTimeout:
            self.fault_observed = False
            self.retryable_ok = False
            self.retryable_detail = "storage_error_retryable: staged upload succeeded while S3 access was denied"

    def _try_denied_upload(self) -> bool:
        assert self.target is not None
        self.deny_attempts += 1
        session_id = self._create_session(f"retry-{self.deny_attempts}")
        try:
            self._upload_part(session_id)
        except ServiceError as error:
            self.retry_session_id = session_id
            self.fault_observed = True
            self.retryable_ok, self.retryable_detail = _assess_storage_error(error, self.target.bucket)
            return True
        self.pre_deny_sessions.append(session_id)
        return False

    def _abort_during_fault(self) -> None:
        try:
            self._abort_session(self.orphan_session_id)
        except ServiceError as error:
            if not error.is_transient:
                raise

    def _wait_for_storage_alert(self) -> None:
        self.session.watch_until(
            lambda: OBJECT_STORAGE_RULE in self.session.inbox_kinds(),
            (DETECTION_LIMIT_SECONDS, f"the '{OBJECT_STORAGE_RULE}' ops inbox entry"),
        )
        self.alert_detected = True

    def _attempt_retry_upload(self) -> None:
        try:
            if not self.retry_part_uploaded:
                self._upload_part(self.retry_session_id)
                self.retry_part_uploaded = True
            self._complete_session(self.retry_session_id)
        except ServiceError as error:
            if _is_retryable_upload_error(error):
                return
            raise
        self.retry_succeeded = True

    def _orphans_cleared(self) -> bool:
        self.orphans_remaining = self._count_orphans()
        return self.orphans_remaining == 0

    def _count_orphans(self) -> int:
        total = 0
        for session_id in (self.orphan_session_id, *self.pre_deny_sessions):
            if session_id:
                total += self._aborted_session_orphans(session_id)
        if self.retry_session_id:
            total += (
                self._completed_session_orphans(self.retry_session_id)
                if self.retry_succeeded
                else self._aborted_session_orphans(self.retry_session_id)
            )
        return total

    def _aborted_session_orphans(self, session_id: str) -> int:
        objects, uploads, _prefix = self._session_artifacts(session_id)
        return len(objects) + len(uploads)

    def _completed_session_orphans(self, session_id: str) -> int:
        objects, uploads, prefix = self._session_artifacts(session_id)
        extra_objects = [
            item for item in objects
            if not str(item.get("Key", "")).removeprefix(prefix).startswith("content")
        ]
        return len(extra_objects) + len(uploads)

    def _session_artifacts(self, session_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
        assert self.target is not None
        prefix = _session_prefix(self.target.key_prefix, session_id)
        objects = self.harness.aws(
            "s3api", "list-objects-v2", "--bucket", self.target.bucket, "--prefix", prefix
        ).get("Contents") or []
        uploads = self.harness.aws(
            "s3api", "list-multipart-uploads", "--bucket", self.target.bucket, "--prefix", prefix
        ).get("Uploads") or []
        return objects, uploads, prefix
