"""Reads one source of evidence, once more after a passing failure, and says why when it cannot be read."""

from __future__ import annotations

from http import HTTPStatus
from typing import Callable, TypeVar

from launch_stack_aws import RETRYABLE_AWS_CODES
from native_ecs_attempt import RetryableStackRead

from .cause_evidence import EvidenceSource, Fact, SourceRead
from .service_api import ServiceError
from .waiting import Deadline

RETRY_SECONDS = 5.0
ACCESS_DENIED = "AccessDenied"

Result = TypeVar("Result")


def read_source(source: EvidenceSource, read: Callable[[], list[Fact]]) -> SourceRead:
    """Only the log may be out of the role's reach; the cases themselves rest on every other source."""
    try:
        return SourceRead(tuple(read()))
    except Exception as error:  # noqa: BLE001
        refused = source is EvidenceSource.LOG and getattr(error, "error_code", "").startswith(ACCESS_DENIED)
        return SourceRead(problem=f"{type(error).__name__}: {error}", refused=refused)


def with_one_retry(read: Callable[[], Result], deadline: Deadline) -> Result:
    try:
        return read()
    except Exception as error:  # noqa: BLE001
        if not _may_pass(error) or deadline.remaining() <= RETRY_SECONDS:
            raise
    deadline.clock.sleep(RETRY_SECONDS)
    return read()


def _may_pass(error: Exception) -> bool:
    if isinstance(error, ServiceError):
        return error.is_transient or error.status == HTTPStatus.TOO_MANY_REQUESTS
    return (isinstance(error, (TimeoutError, RetryableStackRead))
            or getattr(error, "error_code", "") in RETRYABLE_AWS_CODES)
