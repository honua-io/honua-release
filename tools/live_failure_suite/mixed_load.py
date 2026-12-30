"""Exercises autoscaling scale-out, rolling update, and scale-in under bounded concurrent traffic."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .case_session import MixedLoadConfig
from .phase_times import AWAITING_SCALE_IN
from .procedures import UPDATED, CompletedUpdate, check

DATABASE_CONNECTIONS_ALARM = "OpsAlarmDatabaseConnections"
SCALE_OUT_LIMIT_SECONDS = 600.0
SCALE_IN_LIMIT_SECONDS = 1200.0
ROLLING_RELEASE_LIMIT_SECONDS = 1200.0
MAX_BURST_REQUESTS = 320


def load_config_from_spec(parameters: dict[str, Any]) -> MixedLoadConfig:
    return MixedLoadConfig(
        concurrency=int(parameters["concurrency"]),
        reads_per_write=int(parameters["readsPerWrite"]),
        burst_requests=int(parameters["burstRequests"]),
        max_error_rate=float(parameters["maxErrorRate"]),
    )


@dataclass
class MixedLoadRollingUpdate(CompletedUpdate):
    """Drives scale-out with mixed reads and writes, deploys a rolling update under load, and awaits scale-in."""

    baseline_desired: int = 0
    peak_desired: int = 0
    scaled_out: bool = False
    scaled_in: bool = False
    load_active: bool = False
    target_watchdog_mode: str = ""
    requests_before_update: int = 0
    requests_at_recovery: int = 0
    connection_alarm_fired: bool = False
    connection_problems: list[str] = field(default_factory=list)

    def prepare(self) -> None:
        self._load_config()
        current_mode = self._watchdog_mode()
        self.target_watchdog_mode = "Act" if current_mode == "NotifyOnly" else "NotifyOnly"
        self.baseline_desired = self.harness.stack.service()["desiredCount"]
        self.peak_desired = self.baseline_desired
        super().prepare()
        self.session.observers.append(self._observe_round)

    def inject(self) -> None:
        self.load_active = True
        self.session.mark_fault()
        self.session.watch_until(
            self._has_scaled_out, (SCALE_OUT_LIMIT_SECONDS, "the service to scale out under mixed load"))
        self.scaled_out = True
        self.requests_before_update = self.session.mixed_load.total_sent
        self.changes.execute(self.update)

    def confirm_fault(self) -> None:
        self.session.watch_until(
            lambda: bool(self.released_task()) or self.changes.ended_as(UPDATED),
            (ROLLING_RELEASE_LIMIT_SECONDS, "the rolling update under load to reach ECS"),
        )
        if not self.released_task():
            raise RuntimeError("the rolling update ended before releasing a new task definition")

    def restored(self) -> bool:
        if not super().restored():
            return False
        self.requests_at_recovery = self.session.mixed_load.total_sent
        return True

    def gather_evidence(self) -> None:
        self.load_active = False
        self.harness.phases.enter(AWAITING_SCALE_IN)
        self.session.watch_until(
            self._has_scaled_in, (SCALE_IN_LIMIT_SECONDS, "the service to scale back in after load"))
        self.scaled_in = True
        self._check_connection_health()

    def checks(self) -> dict[str, dict[str, Any]]:
        config = self._load_config()
        service = self.harness.stack.service()
        current_desired, running = service["desiredCount"], service["runningCount"]
        released = bool(self.released_task()) and service["taskDefinition"] == self.released_task()
        on_target = self._watchdog_mode() == self.target_watchdog_mode
        update_requests = max(self.requests_at_recovery - self.requests_before_update, 0)
        load = self.session.mixed_load
        error_ok = (
            load.total_sent > 0 and load.reads_sent > 0 and load.writes_sent > 0
            and load.error_rate <= config.max_error_rate
            and self.session.outage_tally.failed == 0
            and self.session.tally.failed == 0
        )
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
                **check(error_ok, self._load_detail(config)),
                "measured": self._load_summary(update_requests),
            },
            "database_connections_healthy": check(
                connections_ok, self._connection_detail(db_status)),
        }

    def notes(self) -> dict[str, Any]:
        update_requests = max(self.requests_at_recovery - self.requests_before_update, 0)
        return {**super().notes(), "load": self._load_summary(update_requests)}

    def clean_up(self) -> None:
        self.load_active = False
        super().clean_up()

    def _load_config(self) -> MixedLoadConfig:
        base = load_config_from_spec(self.spec.injection.parameters)
        scaled_burst = min(base.burst_requests * max(self.baseline_desired, 1), MAX_BURST_REQUESTS)
        return MixedLoadConfig(base.concurrency, base.reads_per_write, scaled_burst, base.max_error_rate)

    def _watchdog_mode(self) -> str:
        params = {item["ParameterKey"]: item.get("ParameterValue") for item in self.harness.stack.parameters()}
        return str(params.get("WatchdogMode") or "")

    def _observe_round(self) -> None:
        if self.load_active:
            self.session.run_mixed_load_burst(self._load_config())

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

    def _load_summary(self, update_requests: int) -> dict[str, Any]:
        load = self.session.mixed_load
        return {
            "baselineDesired": self.baseline_desired,
            "peakDesired": self.peak_desired,
            "sent": load.total_sent,
            "failed": load.total_failed,
            "reads": load.reads_sent,
            "writes": load.writes_sent,
            "errorRate": round(load.error_rate, 4),
            "peakInFlight": load.peak_in_flight,
            "updateRequests": update_requests,
        }

    def _load_detail(self, config: MixedLoadConfig) -> str:
        load = self.session.mixed_load
        outage = self.session.outage_tally
        detail = (
            f"{load.total_failed} of {load.total_sent} mixed requests failed "
            f"({load.error_rate:.2%} <= {config.max_error_rate:.2%}); "
            f"{outage.failed} of {outage.sent} probe writes failed"
        )
        if load.error_samples:
            detail += f"; samples: {'; '.join(load.error_samples)}"
        return detail

    def _connection_detail(self, db_status: str) -> str:
        problems = [
            *(["database connections alarm fired"] if self.connection_alarm_fired else []),
            *self.connection_problems,
            *([] if db_status == "available" else [f"database is {db_status}"]),
        ]
        return "; ".join(problems) or "database connections stayed within threshold and database stayed available"
