"""Exercises autoscaling scale-out, rolling update, and scale-in under independent paced traffic."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

from .case_session import Recovery
from .load_driver import LoadSnapshot, LoadTarget, MixedLoadConfig, MixedLoadDriver, SampledLoadWrite
from .phase_times import AWAITING_SCALE_IN
from .procedures import UPDATED, CompletedUpdate, check

DATABASE_CONNECTIONS_ALARM = "OpsAlarmDatabaseConnections"
SCALE_OUT_LIMIT_SECONDS = 600.0
SCALE_IN_LIMIT_SECONDS = 1200.0
ROLLING_RELEASE_LIMIT_SECONDS = 1200.0
MAX_LOST_WRITE_SAMPLES = 5
# ~180 s scale-out + ~527 s config update + ~600 s alarm monitoring + ~900 s scale-in + ~180 s quiet inbox.
MIXED_LOAD_MINIMUM_SECONDS = 2700.0


def load_config_from_spec(parameters: dict[str, Any]) -> MixedLoadConfig:
    return MixedLoadConfig(
        concurrency=int(parameters["concurrency"]),
        reads_per_write=int(parameters["readsPerWrite"]),
        requests_per_target_per_minute=float(parameters["requestsPerTargetPerMinute"]),
        scale_in_requests_per_target_per_minute=float(parameters["scaleInRequestsPerTargetPerMinute"]),
        max_error_rate=float(parameters["maxErrorRate"]),
    )


@dataclass
class MixedLoadRollingUpdate(CompletedUpdate):
    """Drives scale-out with mixed reads and writes, deploys a rolling update under load, and awaits scale-in."""

    minimum_seconds: ClassVar[float] = MIXED_LOAD_MINIMUM_SECONDS
    baseline_desired: int = 0
    peak_desired: int = 0
    scaled_out: bool = False
    scaled_in: bool = False
    deployment_finished: bool = False
    target_watchdog_mode: str = ""
    driver: MixedLoadDriver | None = None
    verified_writes: int = 0
    lost_writes: int = 0
    lost_write_samples: list[str] = field(default_factory=list)
    connection_alarm_fired: bool = False
    connection_problems: list[str] = field(default_factory=list)

    def prepare(self) -> None:
        config = load_config_from_spec(self.spec.injection.parameters)
        self.baseline_desired = self.harness.stack.service()["desiredCount"]
        self.peak_desired = self.baseline_desired
        target = LoadTarget(self.harness.layer, self.session.probe.probe_id, self.baseline_desired)
        self.driver = MixedLoadDriver(target, config, self.harness.clock)
        super().prepare()
        self.target_watchdog_mode = self.overrides["WatchdogMode"]

    def inject(self) -> None:
        self.session.mark_fault()
        self._require_driver().start()
        self.session.watch_until(
            self._has_scaled_out, (SCALE_OUT_LIMIT_SECONDS, "the service to scale out under mixed load"))
        self.scaled_out = True
        self.timeline.note_prior_tasks()
        self._require_driver().mark_update_started()
        self.changes.execute(self.update)

    def confirm_fault(self) -> None:
        self.session.watch_until(
            lambda: bool(self.released_task()) or self.changes.ended_as(UPDATED),
            (ROLLING_RELEASE_LIMIT_SECONDS, "the rolling update under load to reach ECS"),
        )
        if not self.released_task():
            raise RuntimeError("the rolling update ended before releasing a new task definition")

    def restored(self) -> bool:
        if not self.deployment_finished and self.release_deployment() is not None:
            self.deployment_finished = True
            self._require_driver().mark_update_recovered()
        if not super().restored():
            return False
        if not self.deployment_finished:
            self.deployment_finished = True
            self._require_driver().mark_update_recovered()
        return True

    def judged_recovery(self, recovery: Recovery) -> tuple[float, dict[str, Any]]:
        """Measure rolling-update recovery from change-set execution, excluding scale-out time."""
        if self.changes.executed is None:
            raise RuntimeError("the rolling update has not started")
        return super().judged_recovery(Recovery(self.changes.executed, recovery.recovered))

    def gather_evidence(self) -> None:
        self._require_driver().enter_scale_in()
        self.harness.phases.enter(AWAITING_SCALE_IN)
        try:
            self.session.watch_until(
                self._has_scaled_in, (SCALE_IN_LIMIT_SECONDS, "the service to scale back in after load"))
        finally:
            self._stop_driver()
        self.scaled_in = True
        self._verify_sampled_writes()
        self._check_connection_health()

    def checks(self) -> dict[str, dict[str, Any]]:
        config = load_config_from_spec(self.spec.injection.parameters)
        service = self.harness.stack.service()
        current_desired, running = service["desiredCount"], service["runningCount"]
        released = bool(self.released_task()) and service["taskDefinition"] == self.released_task()
        on_target = self._watchdog_mode() == self.target_watchdog_mode
        snapshot = self._snapshot()
        update_requests = snapshot.during_update.total_sent
        self._check_connection_health()
        db_status = self.harness.stack.database().get("DBInstanceStatus", "")
        connections_ok = not self.connection_alarm_fired and not self.connection_problems and db_status == "available"
        return {
            "scaled_out_under_load": {
                **check(self.scaled_out and self.peak_desired > self.baseline_desired,
                        f"desired tasks scaled from {self.baseline_desired} to {self.peak_desired}"),
                "measured": {"baseline": self.baseline_desired, "peak": self.peak_desired},
            },
            "rolling_update_under_load": check(
                released and on_target and update_requests > 0,
                f"rolling update completed under {update_requests} mixed requests"
                if released and on_target else "rolling update did not activate the new configuration",
            ),
            "scaled_in_after_load": check(
                self.scaled_in and current_desired == self.baseline_desired and running == self.baseline_desired,
                f"service scaled in to {running} of {current_desired} tasks (baseline {self.baseline_desired})",
            ),
            "load_error_rate_bounded": {
                **check(self._load_is_bounded(snapshot, config), self._load_detail(snapshot, config)),
                "measured": self._load_summary(snapshot),
            },
            "database_connections_healthy": check(
                connections_ok, self._connection_detail(db_status)),
        }

    def notes(self) -> dict[str, Any]:
        return {**super().notes(), "load": self._load_summary(self._snapshot())}

    def clean_up(self) -> None:
        self._stop_driver()
        super().clean_up()

    def _require_driver(self) -> MixedLoadDriver:
        if self.driver is None:
            raise RuntimeError("mixed load driver was not prepared")
        return self.driver

    def _stop_driver(self) -> None:
        if self.driver is not None:
            self.driver.stop()

    def _snapshot(self) -> LoadSnapshot:
        return self._require_driver().snapshot()

    def _watchdog_mode(self) -> str:
        params = {item["ParameterKey"]: item.get("ParameterValue") for item in self.harness.stack.parameters()}
        return str(params.get("WatchdogMode") or "")

    def _has_scaled_out(self) -> bool:
        stack = self.harness.stack
        service = stack.service()
        desired, running = service["desiredCount"], service["runningCount"]
        self.peak_desired = max(self.peak_desired, desired)
        return desired > self.baseline_desired and running >= desired and not stack.health_problems()

    def _has_scaled_in(self) -> bool:
        stack = self.harness.stack
        service = stack.service()
        desired, running = service["desiredCount"], service["runningCount"]
        return desired == self.baseline_desired and running == self.baseline_desired and not stack.health_problems()

    def _verify_sampled_writes(self) -> None:
        samples = self._require_driver().sampled_writes()
        for sample in samples:
            self.harness.deadline.require_time("verifying sampled load writes")
            self._verify_one_write(sample)

    def _verify_one_write(self, sample: SampledLoadWrite) -> None:
        observed = self.harness.layer.read_feature(sample.feature_id)
        matches = (
            observed is not None
            and observed.get("probeId") == sample.probe_id
            and observed.get("writtenAt") == sample.written_at
        )
        if matches:
            self.verified_writes += 1
            return
        self.lost_writes += 1
        if len(self.lost_write_samples) < MAX_LOST_WRITE_SAMPLES:
            self.lost_write_samples.append(f"feature {sample.feature_id} missing or mismatched")

    def _load_is_bounded(self, snapshot: LoadSnapshot, config: MixedLoadConfig) -> bool:
        windows = (snapshot.overall, snapshot.during_update, snapshot.during_scale_in)
        return (
            all(
                window.total_sent > 0 and window.reads_sent > 0 and window.writes_sent > 0
                and window.error_rate <= config.max_error_rate
                for window in windows
            )
            and self.verified_writes > 0 and self.lost_writes == 0
            and self.session.outage_tally.failed == 0
            and self.session.tally.failed == 0
        )

    def _check_connection_health(self) -> None:
        stack = self.harness.stack
        alarm_name = stack.installation.resources.get(DATABASE_CONNECTIONS_ALARM)
        if not alarm_name:
            self._record_connection_problem("database connections alarm is missing from the install")
        else:
            if stack.alarm_states((alarm_name,)).get(alarm_name) == "ALARM":
                self.connection_alarm_fired = True
            if self.session.fault is not None and stack.alarm_times(alarm_name, self.injection_started):
                self.connection_alarm_fired = True
        status = stack.database().get("DBInstanceStatus", "")
        if status != "available":
            self._record_connection_problem(f"database is {status}")

    def _record_connection_problem(self, detail: str) -> None:
        if detail not in self.connection_problems:
            self.connection_problems.append(detail)

    def _load_summary(self, snapshot: LoadSnapshot) -> dict[str, Any]:
        overall = snapshot.overall
        during_update = snapshot.during_update
        during_scale_in = snapshot.during_scale_in
        return {
            "baselineDesired": self.baseline_desired,
            "peakDesired": self.peak_desired,
            "targetRequestsPerMinute": round(snapshot.target_rpm, 1),
            "scaleInRequestsPerMinute": round(snapshot.scale_in_rpm, 1),
            "sent": overall.total_sent,
            "failed": overall.total_failed,
            "reads": overall.reads_sent,
            "writes": overall.writes_sent,
            "errorRate": round(overall.error_rate, 6),
            "updateSent": during_update.total_sent,
            "updateFailed": during_update.total_failed,
            "updateErrorRate": round(during_update.error_rate, 6),
            "scaleInSent": during_scale_in.total_sent,
            "scaleInFailed": during_scale_in.total_failed,
            "scaleInErrorRate": round(during_scale_in.error_rate, 6),
            "peakInFlight": snapshot.peak_in_flight,
            "verifiedWrites": self.verified_writes,
            "lostWrites": self.lost_writes,
        }

    def _load_detail(self, snapshot: LoadSnapshot, config: MixedLoadConfig) -> str:
        overall = snapshot.overall
        during_update = snapshot.during_update
        during_scale_in = snapshot.during_scale_in
        outage = self.session.outage_tally
        detail = (
            f"{overall.total_failed} of {overall.total_sent} mixed requests failed "
            f"({overall.error_rate:.3%} <= {config.max_error_rate:.3%}); "
            f"update window: {during_update.total_failed} of {during_update.total_sent} failed "
            f"({during_update.error_rate:.3%} <= {config.max_error_rate:.3%}); "
            f"scale-in window: {during_scale_in.total_failed} of {during_scale_in.total_sent} failed "
            f"({during_scale_in.error_rate:.3%} <= {config.max_error_rate:.3%}); "
            f"{self.verified_writes} sampled load writes verified, {self.lost_writes} lost; "
            f"{outage.failed} of {outage.sent} probe writes failed"
        )
        samples = [
            *during_update.error_samples,
            *during_scale_in.error_samples,
            *overall.error_samples,
            *self.lost_write_samples,
        ]
        unique = list(dict.fromkeys(samples))[:MAX_LOST_WRITE_SAMPLES]
        if unique:
            detail += f"; samples: {'; '.join(unique)}"
        return detail

    def _connection_detail(self, db_status: str) -> str:
        problems = [
            *(["database connections alarm fired"] if self.connection_alarm_fired else []),
            *self.connection_problems,
            *([] if db_status == "available" else [f"database is {db_status}"]),
        ]
        return "; ".join(problems) or "database connections stayed within threshold and database stayed available"
