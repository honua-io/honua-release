"""Behavioral tests for mixed-load scaling, rolling updates under load, and paced driver concurrency."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from tools.live_failure_fake_service import Answer
from tools.live_failure_fakes import INSTALL_RESOURCES
from tools.live_failure_lab import HA, lab
from tools.live_failure_suite import get_case
from tools.live_failure_suite.injectors import TargetContext, change_set_overrides
from tools.live_failure_suite.load_driver import LoadTarget, MixedLoadConfig, MixedLoadDriver
from tools.live_failure_suite.service_api import http_sender
from tools.live_failure_suite.waiting import Clock


def test_mixed_load_rolling_update_scales_out_and_in_on_high_availability_install():
    summary = lab(HA).run("mixed_load_rolling_update")
    assert summary.overall == "pass", [item.error for item in summary.results]
    [result] = summary.results
    by_name = {item.name: item for item in result.assertions}
    assert by_name["scaled_out_under_load"].measured == {"baseline": 2, "peak": 3}
    assert by_name["scaled_in_after_load"].passed is True
    assert by_name["load_error_rate_bounded"].measured["targetRequestsPerMinute"] == 2400.0


def test_mixed_load_rolling_update_fails_when_rate_stays_below_scale_out_threshold(monkeypatch):
    spec = get_case("mixed_load_rolling_update")
    monkeypatch.setitem(spec.injection.parameters, "requestsPerTargetPerMinute", 400)
    monkeypatch.setattr("tools.live_failure_suite.mixed_load.SCALE_OUT_LIMIT_SECONDS", 240.0)
    summary = lab().run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    assert "scale out" in summary.results[0].error


def test_mixed_load_rolling_update_requires_three_consecutive_minutes_to_scale_out(monkeypatch):
    monkeypatch.setattr("tools.live_failure_suite.mixed_load.SCALE_OUT_LIMIT_SECONDS", 120.0)
    summary = lab().run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    assert "scale out" in summary.results[0].error


def test_mixed_load_rolling_update_fails_when_scale_out_does_not_happen(monkeypatch):
    monkeypatch.setattr("tools.live_failure_suite.mixed_load.SCALE_OUT_LIMIT_SECONDS", 20.0)
    subject = lab()
    subject.world.scaling_enabled = False
    summary = subject.run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    assert "scale out" in summary.results[0].error


def test_mixed_load_rolling_update_fails_when_scale_in_does_not_happen(monkeypatch):
    monkeypatch.setattr("tools.live_failure_suite.mixed_load.SCALE_IN_LIMIT_SECONDS", 20.0)
    subject = lab()
    subject.world.scale_in_enabled = False
    summary = subject.run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    assert "scale back in" in summary.results[0].error


def test_mixed_load_rolling_update_fails_when_one_burst_drops_during_update():
    subject = lab()
    original_features = subject.service._features
    dropped = {"remaining": 25}

    def drop_burst_during_update(method, path, options):
        if (subject.world.status == "UPDATE_IN_PROGRESS"
                and method == "GET" and options.get("params") == {"limit": 1}
                and dropped["remaining"] > 0):
            dropped["remaining"] -= 1
            subject.world.note_request()
            return Answer(502)
        return original_features(method, path, options)

    subject.service._features = drop_burst_during_update
    summary = subject.run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    by_name = {item.name: item for item in summary.results[0].assertions}
    assert by_name["load_error_rate_bounded"].passed is False
    assert by_name["load_error_rate_bounded"].measured["updateFailed"] == 25


def test_mixed_load_rolling_update_fails_when_acknowledged_load_writes_are_lost():
    subject = lab()
    original_create = subject.service._create_feature

    def drop_load_writes_during_update(feature):
        answer = original_create(feature)
        probe_id = str((feature.get("properties") or {}).get("probe_id") or "")
        if subject.world.status == "UPDATE_IN_PROGRESS" and "-load-" in probe_id:
            subject.service.features[str(answer.body["id"])] = {}
        return answer

    subject.service._create_feature = drop_load_writes_during_update
    summary = subject.run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    by_name = {item.name: item for item in summary.results[0].assertions}
    assert by_name["load_error_rate_bounded"].passed is False
    assert by_name["load_error_rate_bounded"].measured["lostWrites"] > 0


def test_mixed_load_rolling_update_fails_when_database_connections_alarm_fires():
    subject = lab()
    subject.world.time.after(40, lambda: subject.world.raise_alarm("OpsAlarmDatabaseConnections"))
    summary = subject.run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    by_name = {item.name: item for item in summary.results[0].assertions}
    assert by_name["database_connections_healthy"].passed is False


def test_mixed_load_rolling_update_fails_when_recovery_exceeds_limit(monkeypatch):
    limit = get_case("mixed_load_rolling_update").pass_rule.max_recovery_seconds
    monkeypatch.setattr("tools.live_failure_fakes.RELEASE_SECONDS", limit)
    summary = lab().run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    assert "RTO exceeded" in summary.results[0].error


def test_mixed_load_driver_overlaps_requests_and_paces_independently_of_polling():
    overlap = threading.Barrier(2, timeout=2.0)
    overlapping_seen = threading.Event()
    counter = {"id": 0}
    counter_lock = threading.Lock()

    class BlockingLayer:
        def read_items(self):
            if not overlapping_seen.is_set():
                try:
                    overlap.wait()
                    overlapping_seen.set()
                except threading.BrokenBarrierError:
                    pass
            return {"numberMatched": 1}

        def write_load_feature(self, _probe_id, _written_at):
            with counter_lock:
                counter["id"] += 1
                return str(counter["id"])

    config = MixedLoadConfig(
        concurrency=4, reads_per_write=4, requests_per_target_per_minute=6000.0, max_error_rate=0.001)
    driver = MixedLoadDriver(LoadTarget(BlockingLayer(), "probe-real", 1), config, Clock())
    driver.start()
    try:
        assert overlapping_seen.wait(timeout=2.0), "requests did not overlap concurrently"
        time.sleep(0.1)
    finally:
        driver.stop()
    snapshot = driver.snapshot()
    assert snapshot.peak_in_flight >= 2
    assert snapshot.overall.reads_sent > 0 and snapshot.overall.writes_sent > 0


def test_http_sender_uses_one_session_per_worker_thread(monkeypatch):
    created: list[int] = []

    class FakeSession:
        def __init__(self):
            self.token = len(created) + 1
            created.append(self.token)

        def request(self, _method, _url, **_options):
            return self.token

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=FakeSession))
    send = http_sender()
    barrier = threading.Barrier(2, timeout=2.0)

    def call_twice(_index):
        barrier.wait()
        first = send("GET", "https://example.invalid")
        second = send("GET", "https://example.invalid")
        assert first == second
        return first

    with ThreadPoolExecutor(max_workers=2) as pool:
        tokens = list(pool.map(call_twice, range(2)))
    assert len(set(tokens)) == 2


def test_mixed_load_config_rejects_unbounded_or_invalid_values():
    for bad in (
        {"concurrency": 0, "reads_per_write": 9, "requests_per_target_per_minute": 1200, "max_error_rate": 0.001},
        {"concurrency": 4, "reads_per_write": 0, "requests_per_target_per_minute": 1200, "max_error_rate": 0.001},
        {"concurrency": 4, "reads_per_write": 9, "requests_per_target_per_minute": 0, "max_error_rate": 0.001},
        {"concurrency": 4, "reads_per_write": 9, "requests_per_target_per_minute": 1200, "max_error_rate": -0.01},
        {"concurrency": 4, "reads_per_write": 9, "requests_per_target_per_minute": 1200, "max_error_rate": 1.5},
        {"concurrency": 4, "reads_per_write": 9, "requests_per_target_per_minute": 1200, "max_error_rate": 0.001,
         "verify_write_sample": 0},
    ):
        with pytest.raises(ValueError):
            MixedLoadConfig(**bad)


def test_mixed_load_rolling_update_toggles_watchdog_mode_for_consecutive_runs():
    spec = get_case("mixed_load_rolling_update")
    context = TargetContext(stack_name="honua-gate-7", region="us-east-1", client_token="tok-1")
    act_stack = {"Parameters": [{"ParameterKey": "WatchdogMode", "ParameterValue": "Act"}]}
    notify_stack = {"Parameters": [{"ParameterKey": "WatchdogMode", "ParameterValue": "NotifyOnly"}]}
    assert change_set_overrides(spec, context, act_stack) == {"WatchdogMode": "NotifyOnly"}
    assert change_set_overrides(spec, context, notify_stack) == {"WatchdogMode": "Act"}


def test_mixed_load_rolling_update_fails_closed_when_db_connections_alarm_is_missing(monkeypatch):
    monkeypatch.delitem(INSTALL_RESOURCES, "OpsAlarmDatabaseConnections")
    summary = lab().run("mixed_load_rolling_update")
    assert summary.overall == "fail"
    by_name = {item.name: item for item in summary.results[0].assertions}
    assert by_name["database_connections_healthy"].passed is False
    assert "missing" in by_name["database_connections_healthy"].detail
