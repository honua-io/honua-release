"""Deterministic bounded parser fuzzing runner and reproducer engine."""

from __future__ import annotations

import base64
from dataclasses import dataclass, replace
import http.client
import random
import time

from .client import (
    HTTP_BAD_REQUEST,
    HTTP_SERVER_ERROR,
    HttpResult,
    RequestSpec,
    TargetConfig,
    check_readiness,
    find_error_leaks,
    geoservices_error_object,
    send_http,
)
from .parser_fuzz_payloads import SURFACE_REQUEST_BUILDERS
from .xml_routes import SOAP_PATH, SOAP_READER_REFUSAL

DEFAULT_BUDGET_S = 60.0
DEFAULT_PER_CASE_TIMEOUT_S = 5.0
DEFAULT_MAX_CASES_PER_SURFACE = 25
MS_PER_SECOND = 1000.0
SENSITIVE_HEADERS = frozenset({"authorization", "cookie", "x-api-key", "x-honua-csrf"})

FUZZ_SURFACES = (
    "cql2",
    "odata",
    "geoservices-where",
    "wkt-geojson",
    "xml-wfs-soap",
    "zip-import",
)


@dataclass(frozen=True)
class FuzzConfig:
    """Bounded execution budget and deterministic seed for parser fuzzing."""

    seed: int
    budget_s: float = DEFAULT_BUDGET_S
    per_case_timeout_s: float = DEFAULT_PER_CASE_TIMEOUT_S
    max_cases_per_surface: int = DEFAULT_MAX_CASES_PER_SURFACE


@dataclass(frozen=True)
class FuzzCase:
    """Single deterministic fuzz request bound to a surface and index."""

    surface: str
    case_index: int
    spec: RequestSpec


@dataclass(frozen=True)
class FuzzFailure:
    """Reproducible crash, 5xx, timeout, or leak artifact entry."""

    surface: str
    case_index: int
    seed: int
    method: str
    path: str
    headers: dict[str, str]
    body_b64: str
    status: int | None
    elapsed_ms: float
    reason: str


@dataclass(frozen=True)
class FuzzSurfaceSummary:
    """Per-surface execution metrics."""

    surface: str
    cases_executed: int
    passed: int
    failed: int
    max_elapsed_ms: float
    readiness_ok: bool


@dataclass(frozen=True)
class FuzzRunResult:
    """Complete parser fuzzing result with per-surface metrics and reproducers."""

    seed: int
    budget_s: float
    elapsed_s: float
    surfaces: tuple[FuzzSurfaceSummary, ...]
    failures: tuple[FuzzFailure, ...]


def _redact_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        key: ("<redacted>" if key.lower() in SENSITIVE_HEADERS else value)
        for key, value in headers.items()
    }


def _failure_record(case: FuzzCase, seed: int, detail: tuple[int | None, float, str]) -> FuzzFailure:
    status, elapsed_ms, reason = detail
    encoded_body = base64.b64encode(case.spec.body or b"").decode("ascii")
    return FuzzFailure(
        surface=case.surface,
        case_index=case.case_index,
        seed=seed,
        method=case.spec.method,
        path=case.spec.path,
        headers=_redact_headers(case.spec.headers),
        body_b64=encoded_body,
        status=status,
        elapsed_ms=round(elapsed_ms, 2),
        reason=reason,
    )


def _geoservices_error_reason(geo_error: dict[str, object]) -> str | None:
    code = geo_error.get("code")
    if not isinstance(code, int) or isinstance(code, bool):
        return f"invalid GeoServices error code {code!r}"
    if code >= HTTP_SERVER_ERROR:
        return f"unhandled GeoServices server error {code}"
    return None


def _response_failure_reason(target: TargetConfig, case: FuzzCase, result: HttpResult) -> str | None:
    if result.status >= HTTP_SERVER_ERROR:
        return f"unhandled server error HTTP {result.status}"
    geo_error = geoservices_error_object(result)
    leak_target = replace(result, status=HTTP_BAD_REQUEST) if geo_error is not None else result
    leaks = find_error_leaks(leak_target, secrets=target.secrets)
    geo_reason = _geoservices_error_reason(geo_error) if geo_error is not None else None
    if geo_reason is not None:
        return f"{geo_reason}; error detail leak: {leaks}" if leaks else geo_reason
    if leaks:
        return f"error detail leak: {leaks}"
    if case.spec.path == SOAP_PATH and SOAP_READER_REFUSAL not in result.text:
        return f"malformed XML not refused as such: HTTP {result.status}"
    return None


def _evaluate_case(
    target: TargetConfig, case: FuzzCase, config: FuzzConfig
) -> tuple[float, FuzzFailure | None]:
    started = time.perf_counter()
    try:
        result: HttpResult = send_http(target.base_url, case.spec, timeout=config.per_case_timeout_s)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        elapsed_ms = (time.perf_counter() - started) * MS_PER_SECOND
        reason = f"transport/timeout failure: {type(exc).__name__}: {exc}"
        return elapsed_ms, _failure_record(case, config.seed, (None, elapsed_ms, reason))
    reason = _response_failure_reason(target, case, result)
    budget_ms = config.per_case_timeout_s * MS_PER_SECOND
    if reason is None and result.elapsed_ms > budget_ms:
        reason = f"latency blowup {result.elapsed_ms:.1f}ms > {budget_ms:.0f}ms"
    if reason is not None:
        return result.elapsed_ms, _failure_record(case, config.seed, (result.status, result.elapsed_ms, reason))
    return result.elapsed_ms, None


def _readiness_failure(target: TargetConfig, surface: str, seed: int) -> FuzzFailure | None:
    readiness = check_readiness(target)
    if readiness.passed:
        return None
    return FuzzFailure(
        surface=surface, case_index=-1, seed=seed, method="GET", path="/healthz/ready",
        headers={}, body_b64="", status=readiness.status, elapsed_ms=readiness.elapsed_ms or 0.0,
        reason=f"post-surface readiness failed: {readiness.detail}",
    )


def _untested_surface(surface: str, seed: int) -> tuple[FuzzSurfaceSummary, FuzzFailure]:
    failure = FuzzFailure(
        surface=surface, case_index=-1, seed=seed, method="NONE", path="",
        headers={}, body_b64="", status=None, elapsed_ms=0.0,
        reason="budget exhausted before executing any fuzz cases for surface",
    )
    summary = FuzzSurfaceSummary(
        surface=surface, cases_executed=0, passed=0, failed=1, max_elapsed_ms=0.0, readiness_ok=False,
    )
    return summary, failure


def _run_surface(
    target: TargetConfig, config: FuzzConfig, surface_budget: tuple[str, float]
) -> tuple[FuzzSurfaceSummary, list[FuzzFailure]]:
    surface, deadline = surface_budget
    if time.monotonic() >= deadline:
        summary, err = _untested_surface(surface, config.seed)
        return summary, [err]
    rng = random.Random(config.seed * 31 + FUZZ_SURFACES.index(surface))
    builder = SURFACE_REQUEST_BUILDERS[surface]
    executed = 0
    max_ms = 0.0
    failures: list[FuzzFailure] = []
    for index in range(config.max_cases_per_surface):
        if index > 0 and time.monotonic() >= deadline:
            break
        case = FuzzCase(surface, index, builder(rng, target, index))
        elapsed_ms, failure = _evaluate_case(target, case, config)
        executed += 1
        max_ms = max(max_ms, elapsed_ms)
        if failure is not None:
            failures.append(failure)
    readiness_err = _readiness_failure(target, surface, config.seed)
    if readiness_err is not None:
        failures.append(readiness_err)
    case_failures = sum(1 for item in failures if item.case_index >= 0)
    summary = FuzzSurfaceSummary(
        surface=surface, cases_executed=executed, passed=executed - case_failures,
        failed=len(failures), max_elapsed_ms=round(max_ms, 2), readiness_ok=readiness_err is None,
    )
    return summary, failures


def run_parser_fuzzing(target: TargetConfig, config: FuzzConfig) -> FuzzRunResult:
    """Execute bounded deterministic parser fuzzing across all six parser surfaces."""
    started = time.monotonic()
    total_deadline = started + max(0.0, config.budget_s)
    per_surface_budget = max(0.0, config.budget_s / len(FUZZ_SURFACES))
    summaries: list[FuzzSurfaceSummary] = []
    all_failures: list[FuzzFailure] = []
    for idx, surface in enumerate(FUZZ_SURFACES):
        remaining = max(0.0, total_deadline - time.monotonic())
        if remaining <= 0.0:
            summary, err = _untested_surface(surface, config.seed)
            summaries.append(summary)
            all_failures.append(err)
            continue
        slice_s = max(per_surface_budget, remaining / (len(FUZZ_SURFACES) - idx))
        surface_deadline = min(total_deadline, time.monotonic() + slice_s)
        summary, failures = _run_surface(target, config, (surface, surface_deadline))
        summaries.append(summary)
        all_failures.extend(failures)
    return FuzzRunResult(
        seed=config.seed,
        budget_s=config.budget_s,
        elapsed_s=round(time.monotonic() - started, 2),
        surfaces=tuple(summaries),
        failures=tuple(all_failures),
    )


def replay_reproducer(
    target: TargetConfig, entry: dict[str, object], timeout_s: float = DEFAULT_PER_CASE_TIMEOUT_S
) -> FuzzFailure | None:
    """Replay a recorded reproducer entry against a live target and return any failure."""
    headers = {str(k): str(v) for k, v in dict(entry.get("headers") or {}).items()}
    if headers.get("X-API-Key") == "<redacted>" and target.admin_key:
        headers["X-API-Key"] = target.admin_key
    body_b64 = str(entry.get("body_b64") or "")
    body = base64.b64decode(body_b64) if body_b64 else None
    case = FuzzCase(
        surface=str(entry.get("surface") or "replay"),
        case_index=int(entry.get("case_index", 0)),
        spec=RequestSpec(str(entry.get("method") or "GET"), str(entry.get("path") or "/"), headers, body),
    )
    _, failure = _evaluate_case(target, case, FuzzConfig(seed=int(entry.get("seed", 0)), per_case_timeout_s=timeout_s))
    return failure
