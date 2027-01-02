"""Canonical scenario: GeoServices error surfacing.

Seeded from sdk-js#309, sdk-python#122, server#2243.

Assert: when the server returns an HTTP 200 with a GeoServices `{error: ...}` body, EVERY SDK must
RAISE (not return success), and the in-band error metric `honua_geoservices_error_total` must increment.
This couples the SDK contract bug (clients trusting the 200 status line) to the telemetry gate (a server
blind to its own error rate). NO mocks: each SDK probe hits the real composed server.

Mechanics:
  1. scrape honua_geoservices_error_total (before)
  2. run each language probe; each forces a 200+{error} via the SDK and exits 0 only if the SDK raised
  3. scrape the metric again (after) and assert it increased by at least the number of erroring calls
"""
from __future__ import annotations

import time
from pathlib import Path

from runner.harness import Ctx, MetricsScrapeError, run_probe, scrape_metric
from runner.report import Result, Status

META = {
    "name": "geoservices-error-surfacing",
    "seeded_from": "sdk-js#309, sdk-python#122, server#2243",
    "requires_server": True,
}

ERROR_METRIC = "honua_geoservices_error_total"
PROBES_DIR = Path(__file__).parent / "probes"
PROBES = {
    "python": PROBES_DIR / "probe.py",
    "js": PROBES_DIR / "probe.mjs",
    "dotnet": PROBES_DIR / "dotnet",  # project dir for `dotnet run`
}


def _record_scrape_error(evidence: dict, exc: MetricsScrapeError) -> None:
    evidence["metric_error"] = str(exc)
    if exc.status_code is not None:
        evidence["metric_http_status"] = exc.status_code


def _poll_metric(metrics_url: str, target_value: float, attempts: int) -> tuple[float | None, MetricsScrapeError | None]:
    last_error: MetricsScrapeError | None = None
    value: float | None = None
    for attempt in range(attempts):
        try:
            value = scrape_metric(metrics_url, ERROR_METRIC)
            last_error = None
        except MetricsScrapeError as exc:
            last_error = exc
            if exc.status_code in (401, 403):
                return None, exc
        else:
            if value is not None and value >= target_value:
                return value, None
        if attempt < attempts - 1:
            time.sleep(1)
    return value, last_error


def run(ctx: Ctx) -> Result:
    evidence: dict = {"probes": {}, "metric": ERROR_METRIC}

    try:
        before = scrape_metric(ctx.metrics_url, ERROR_METRIC)
    except MetricsScrapeError as exc:
        _record_scrape_error(evidence, exc)
        return Result(
            scenario=META["name"], status=Status.FAIL, seeded_from=META["seeded_from"],
            why=f"unable to scrape {ERROR_METRIC}: {exc}", evidence=evidence,
        )
    evidence["metric_before"] = before
    baseline = before if before is not None else 0.0

    erroring_calls = 0
    completed_probes = 0
    failures: list[str] = []

    for short, path in PROBES.items():
        if not ctx.sdk_available(short):
            evidence["probes"][short] = "skipped: toolchain unavailable"
            failures.append(f"{short}: required SDK toolchain unavailable")
            continue
        if not ctx.manifest.sdks[short].is_real:
            # SDK pin is a placeholder — the probe would have nothing real to import.
            evidence["probes"][short] = "blocked: SDK version is a placeholder (TBD)"
            failures.append(f"{short}: SDK pin is not a real frozen version")
            continue

        probe_before_error: MetricsScrapeError | None = None
        try:
            probe_before_raw = scrape_metric(ctx.metrics_url, ERROR_METRIC)
        except MetricsScrapeError as exc:
            probe_before_raw = None
            probe_before_error = exc
        probe_before = probe_before_raw if probe_before_raw is not None else 0.0
        pr = run_probe(short, path, ctx)
        probe_after, probe_after_error = _poll_metric(ctx.metrics_url, probe_before + 1, 3)
        probe_error = probe_after_error or probe_before_error
        probe_evidence: dict = {
            "exit": pr.exit_code,
            "stdout": pr.stdout.strip()[-500:],
            "stderr": pr.stderr.strip()[-500:],
            "metric_before": probe_before_raw,
            "metric_after": probe_after,
        }
        if probe_error is not None:
            _record_scrape_error(probe_evidence, probe_error)
        evidence["probes"][short] = probe_evidence
        if pr.skipped:
            failures.append(f"{short}: frozen SDK was not installed/importable")
            continue
        completed_probes += 1
        erroring_calls += 1
        if pr.failed:
            # The audit bug: SDK returned success on a 200+{error}.
            failures.append(f"{short}: SDK did not raise its typed error on 200+{{error}}")
        if probe_error is not None:
            failures.append(f"{short}: unable to scrape {ERROR_METRIC}: {probe_error}")
        elif probe_after is None or probe_after - probe_before < 1:
            failures.append(
                f"{short}: {ERROR_METRIC} did not increment for its 200+{{error}} request "
                f"(before={probe_before_raw}, after={probe_after})"
            )

    # If no probe could actually run against a real SDK, this is BLOCKED, not a pass — we refuse to
    # manufacture a green (AGENTS.md: a gate that can't fail is worse than no gate).
    if completed_probes == 0:
        return Result(
            scenario=META["name"], status=Status.BLOCKED, seeded_from=META["seeded_from"],
            why="no certified SDK probe ran against the candidate",
            evidence=evidence,
        )

    # Metric assertion (ties the observability gate).
    after, after_error = _poll_metric(ctx.metrics_url, baseline + erroring_calls, 10)
    evidence["metric_after"] = after
    metric_ok = False
    if after_error is not None:
        _record_scrape_error(evidence, after_error)
        failures.append(f"unable to scrape {ERROR_METRIC}: {after_error}")
    elif after is None:
        failures.append(
            f"{ERROR_METRIC} not exposed (before={before}, after={after}) — in-band error metric "
            "is not wired (server#2243)"
        )
    elif after - baseline < erroring_calls:
        failures.append(
            f"{ERROR_METRIC} only rose by {after - baseline}, expected >= {erroring_calls}"
        )
    else:
        metric_ok = True
    evidence["metric_incremented"] = metric_ok

    if failures:
        return Result(
            scenario=META["name"], status=Status.FAIL, seeded_from=META["seeded_from"],
            why="; ".join(failures), evidence=evidence,
        )
    return Result(
        scenario=META["name"], status=Status.PASS, seeded_from=META["seeded_from"],
        why=f"all three frozen SDKs raised typed errors; {ERROR_METRIC} incremented by at least {erroring_calls}",
        evidence=evidence,
    )
