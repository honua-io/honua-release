"""HTTP client for the installed service, and the parts of its API the suite uses."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from http import HTTPStatus
import threading
from typing import Any, Callable

NO_ANSWER = 0
REQUEST_TIMEOUT_SECONDS = 10
UPLOAD_TIMEOUT_SECONDS = 300
FAULT_HEADER = "X-Honua-Qualification-Fault"
FINDINGS_PATH = "/api/v1/admin/observability/findings"
API_KEYS_PATH = "/api/v1/admin/api-keys"
IMPORT_UPLOAD_PATH = "/api/v1/admin/import/upload"
IMPORT_JOBS_PATH = "/api/v1/admin/import/jobs"
UPLOAD_SESSIONS_PATH = "/api/v1/admin/upload-sessions"
CONNECTIONS_PATH = "/api/v1/admin/connections"
COLLECTIONS_PATH = "/ogc/features/collections"
JOBS_PATH = "/api/v1/admin/jobs"
LIVENESS_PATH = "/healthz/live"
LIVENESS_TIMEOUT_SECONDS = 5
NOT_FOUND = 404
# The sum of the other sources: incomplete whenever one of them is not configured, so it says nothing of its own.
ALL_SOURCES = "honua_ops_findings"
# A scheduled check that cannot finish opens an entry of its own. One stays unavailable for good on an install whose role
# may send to the alert topic but not read it.
SELF_CHECK_SOURCES = "honua_ops_findings.self-check."
# The server gives a source it was never set up to read its own word, apart from one it failed to read.
READ_COMPLETENESS = ("complete", "notConfigured")
CORRELATION_HEADER = "X-Correlation-ID"
USER_AGENT = "honua-live-failure-suite"


class ServiceError(RuntimeError):
    """The service did not do what was asked; status 0 means it did not answer."""

    def __init__(self, message: str, status: int = NO_ANSWER, headers: Mapping[str, str] | None = None) -> None:
        super().__init__(message)
        lowered = {str(key).lower(): str(value) for key, value in (headers or {}).items()}
        self.status = status
        self.fault = lowered.get(FAULT_HEADER.lower(), "")
        self.correlation_id = lowered.get(CORRELATION_HEADER.lower(), "")
        self.retry_after = lowered.get("retry-after", "")
        self.body = ""

    @property
    def is_transient(self) -> bool:
        """No answer, or an error of the server's own, says nothing about what was asked for."""
        return self.status == NO_ANSWER or self.status >= HTTPStatus.INTERNAL_SERVER_ERROR


@dataclass(frozen=True)
class InboxAnswer:
    entries: list[dict[str, Any]]
    # The sources the server could not read for this answer, so that an entry of theirs may be missing.
    unread_sources: list[str]


@dataclass(frozen=True)
class ServiceApi:
    """Calls one https origin with one API key; redirects are refused so the key never leaves the origin."""

    origin: str
    api_key: str
    send: Callable[..., Any]

    def request(self, method: str, path: str, **options: Any) -> Any:
        """Return the decoded answer of a successful request, unwrapped from its data envelope."""
        options.setdefault("timeout", REQUEST_TIMEOUT_SECONDS)
        headers = {"X-API-Key": self.api_key, "User-Agent": USER_AGENT, "Cache-Control": "no-cache",
                   **options.pop("headers", {})}
        try:
            response = self.send(method, self.origin + path, headers=headers, allow_redirects=False, **options)
        except OSError as error:
            raise ServiceError(f"{method} {path} got no answer: {type(error).__name__}") from error
        if not HTTPStatus.OK <= response.status_code < HTTPStatus.MULTIPLE_CHOICES:
            error = ServiceError(f"{method} {path} answered {response.status_code}", response.status_code, response.headers)
            error.body = getattr(response, "text", "")
            raise error
        if not response.content:
            return {}
        try:
            body = response.json()
        except ValueError as error:
            raise ServiceError(f"{method} {path} answered without JSON", response.status_code) from error
        return body["data"] if isinstance(body, dict) and "data" in body else body

    def status_of(self, path: str) -> int:
        """The status a page answers with, whatever its body holds; 0 when nothing answered."""
        try:
            return self.send("GET", self.origin + path, headers={"User-Agent": USER_AGENT, "Cache-Control": "no-cache"},
                             allow_redirects=False, timeout=LIVENESS_TIMEOUT_SECONDS).status_code
        except OSError:
            return NO_ANSWER

    def with_key(self, api_key: str) -> ServiceApi:
        return ServiceApi(self.origin, api_key, self.send)

    def findings(self) -> InboxAnswer:
        answer = self.request("GET", FINDINGS_PATH)
        found = answer.get("findings")
        if not isinstance(found, list) or not all(isinstance(entry, dict) for entry in found):
            raise ServiceError("the ops inbox answered without a findings list")
        return InboxAnswer(found, _unread_sources(answer))


def _unread_sources(answer: dict[str, Any]) -> list[str]:
    sources = (answer.get("evidencePosture") or {}).get("sources")
    if not sources:
        raise ServiceError("the ops inbox answered without saying which sources it read")
    return [f"{source['sourceId']} ({source['completeness']})" for source in sources
            if source["completeness"] not in READ_COMPLETENESS and source["sourceId"] != ALL_SOURCES
            and not source["sourceId"].startswith(SELF_CHECK_SOURCES)]


def http_sender() -> Callable[..., Any]:
    import requests
    local = threading.local()

    def send(method: str, url: str, **options: Any) -> Any:
        session = getattr(local, "session", None)
        if session is None:
            session = requests.Session()
            local.session = session
        return session.request(method, url, **options)

    return send
