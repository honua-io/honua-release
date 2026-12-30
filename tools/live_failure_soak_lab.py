"""The in-memory install a soak runs against in its tests: direct faults, edits, and pages of stored features."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from pathlib import Path
from typing import Any

from server_answer_shapes import PROTOCOL_PROBLEM, problem
from tools.live_failure_fake_service import FAILED, OPERATOR_KEY, REQUEST_SECONDS, Answer, FakeService
from tools.live_failure_fakes import ALARMS, BAD_IMAGE, GOOD_IMAGE, REGION, STACK_NAME, FakeAws, World
from tools.live_failure_installer_fake import TEMPLATE_URL, FakeInstallerScript
from tools.live_failure_suite.cause_catalogue import CAUSE_EVIDENCE, issues_behind
from tools.live_failure_suite.cause_evidence import EvidenceSettings, IssueStates
from tools.live_failure_suite.injectors import TargetContext
from tools.live_failure_suite.installer_update import InstallerUpdateScript
from tools.live_failure_suite.live import LiveInputs, connect
from tools.live_failure_suite.models import StackVariant
from tools.live_failure_suite.soak.faults import FAULTS
from tools.live_failure_suite.soak.plan import PlannedInjection, SoakPlan, SoakRequest
from tools.live_failure_suite.soak.report import SoakRun
from tools.live_failure_suite.soak.runner import SoakRunner, require_disposable_install
from tools.live_failure_suite.worker_job import job_rows

RUN_TOKEN = "run-1"
ALARM_TITLE = "Alarm {name} is active"
IMPORTED_BY_LOAD = "imported_soak_import"
ALARM_CLEARS_SECONDS = 60
HEARTBEAT_LOST_SECONDS = 200
DATABASE_STOPS_SECONDS = 300
WATCHDOG_STARTS_SECONDS = 600


class SoakAws(FakeAws):
    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.attempt_tag = RUN_TOKEN
        self.database_status = "available"
        self.watchdog_acts = True
        self.alarm_explanation = "The database is running out of storage and connections."
        self.watchdog_explanation = "The watchdog has stopped reporting."
        # How long AWS takes to stop a task; the default is at once.
        self.stop_task_seconds = 0.0

    def cloudformation_describe_stacks(self, options: dict[str, str], args: list[str]) -> dict[str, Any]:
        answer = super().cloudformation_describe_stacks(options, args)
        answer["Stacks"][0]["Tags"].append({"Key": "HonuaGateAttempt", "Value": self.attempt_tag})
        return answer

    def cloudformation_execute_change_set(self, options: dict[str, str], args: list[str]) -> dict[str, Any]:
        """The site-down alarm follows the watchdog's heartbeat."""
        was_stopped = self.world.parameters["QualificationFault"] == "WatchdogStopped"
        answer = super().cloudformation_execute_change_set(options, args)
        if self.world.parameters["QualificationFault"] == "WatchdogStopped":
            self.world.time.after(HEARTBEAT_LOST_SECONDS, self._report_site_down)
        elif was_stopped:
            self.world.time.after(HEARTBEAT_LOST_SECONDS, self.world.clear_alarms)
        return answer

    def _report_site_down(self) -> None:
        self.world.alarms[ALARMS["OpsAlarmSiteDown"]] = "ALARM"
        self.world.find("cloudwatch-alarm", title=ALARM_TITLE.format(name=ALARMS["OpsAlarmSiteDown"]),
                        explanation=self.watchdog_explanation)

    def ecs_stop_task(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        world = self.world
        world.time.advance(self.stop_task_seconds)
        if options["--task"] not in world.tasks:
            return {}
        world.tasks.insert(0, world.tasks.pop(world.tasks.index(options["--task"])))
        world.retire(world.stop_task(), ("UserInitiated", options["--reason"]), {"exitCode": 0})
        return {}

    def rds_describe_db_instances(self, options: dict[str, str], args: list[str]) -> dict[str, Any]:
        answer = super().rds_describe_db_instances(options, args)
        answer["DBInstances"][0]["DBInstanceStatus"] = self.database_status
        return answer

    def rds_stop_db_instance(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        self.database_status, self.world.reachable = "stopping", False
        self.world.time.after(DATABASE_STOPS_SECONDS, lambda: setattr(self, "database_status", "stopped"))
        if self.watchdog_acts:
            self.world.time.after(WATCHDOG_STARTS_SECONDS, self._recover_database)
        return {}

    def rds_start_db_instance(self, _options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        self._recover_database()
        return {}

    def _recover_database(self) -> None:
        self.database_status, self.world.reachable = "available", True
        self.world.report_watchdog_stage("recovered")

    def cloudwatch_set_alarm_state(self, options: dict[str, str], _args: list[str]) -> dict[str, Any]:
        name = options["--alarm-name"]
        if options["--state-value"] == "OK":
            self.world.clear_alarms()
            return {}
        self.world.alarms[name] = "ALARM"
        self.world.find("cloudwatch-alarm", title=ALARM_TITLE.format(name=name), explanation=self.alarm_explanation)
        self.world.time.after(ALARM_CLEARS_SECONDS, self.world.clear_alarms)
        return {}


class SoakService(FakeService):
    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.lose_record = ""
        self.duplicate_record = ""
        self.alter_record = ""
        # Changes one row of every small import, or none.
        self.alter_rows = False
        self.fail_small_imports = False
        # Refuses one edit of this many, or none.
        self.fail_every_nth_edit = 0
        self.edits = 0

    def send(self, method: str, url: str, **options: Any) -> Answer:
        """A request takes its time also while the load runs, which keeps the usual fake's clock still."""
        if self.world.time.has_listeners:
            self.world.time.advance(REQUEST_SECONDS)
        return super().send(method, url, **options)

    def _use_connection(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        """An install that heals itself takes up a rotated password without anyone listing its connections."""
        if self.stored_password is not None:
            self.stored_password = self.world.database_password
        return super()._use_connection(method, path, options)

    def _features(self, method: str, path: str, options: dict[str, Any]) -> Answer:
        item = re.fullmatch(r"/ogc/features/collections/[^/]+/items/(.+)", path)
        if method == "PUT" and item:
            self.edits += 1
            if self.fail_every_nth_edit and self.edits % self.fail_every_nth_edit == 0:
                return Answer(500)
            if item[1] not in self.features:
                return Answer(404, problem(404, kind=PROTOCOL_PROBLEM))
            self.features[item[1]] = {**json.loads(options["data"]), "id": int(item[1])}
            return Answer(200, self.features[item[1]])
        if method == "GET" and "offset" in (options.get("params") or {}):
            table = self.table_of(path)
            stored = self._imported_rows(table) if table.startswith(IMPORTED_BY_LOAD) else self._probe_features()
            offset = options["params"]["offset"]
            return Answer(200, {"features": stored[offset:offset + min(options["params"]["limit"], 100)]})
        return super()._features(method, path, options)

    def _import(self, options: dict[str, Any]) -> Answer:
        answer = super()._import(options)
        if self.fail_small_imports and options["data"]["TableName"].startswith("soak_import"):
            self.jobs[answer.body["jobId"]].outcome = FAILED
        return answer

    def _imported_rows(self, table: str) -> list[dict[str, Any]]:
        _, *rows = job_rows(self.tables[table])
        parsed = [row.rstrip("\n").split(",") for row in rows]
        features = [{"properties": {"name": name}, "geometry": {"coordinates": [float(longitude), float(latitude)]}}
                    for name, longitude, latitude in parsed]
        if self.alter_rows:
            features[-1]["properties"]["name"] = "altered"
        return features

    def _probe_features(self) -> list[dict[str, Any]]:
        stored = [feature for feature in self.features.values() if feature and not self._is_lost(feature)]
        stored += [feature for feature in stored if self._is(feature, self.duplicate_record)]
        return [self._altered(feature) if self._is(feature, self.alter_record) else feature for feature in stored]

    @staticmethod
    def _altered(feature: dict[str, Any]) -> dict[str, Any]:
        return {**feature, "properties": {**feature["properties"], "written_at": "never sent"}}

    def _is_lost(self, feature: dict[str, Any]) -> bool:
        return self._is(feature, self.lose_record)

    @staticmethod
    def _is(feature: dict[str, Any], record_id: str) -> bool:
        return bool(record_id) and feature["properties"]["probe_id"] == record_id


@dataclass
class SoakLab:
    world: World
    aws: SoakAws = field(init=False)
    service: SoakService = field(init=False)
    # Closed once the suite may read what the open issues still keep from it.
    issue_state: str = "open"
    minutes: float = 900

    def __post_init__(self) -> None:
        self.world.alarm_title = ALARM_TITLE
        self.aws, self.service = SoakAws(self.world), SoakService(self.world)

    def soak(self, *fault_ids: str) -> SoakRun:
        """Faults named here run in this order; one that ends in "+" gets a second fault on top."""
        injections = tuple(self._planned(number, name) for number, name in enumerate(fault_ids, start=1))
        plan = SoakPlan(SoakRequest(1, 600, self.world.variant), injections)
        context = TargetContext(
            stack_name=STACK_NAME, region=REGION, stack_variant=self.world.variant,
            good_image_uri=GOOD_IMAGE, bad_image_uri=BAD_IMAGE, client_token=RUN_TOKEN)
        issues = IssueStates(dict.fromkeys(issues_behind(list(CAUSE_EVIDENCE)), self.issue_state))
        harness = connect([item.fault.spec for item in injections], context, LiveInputs(
            aws=self.aws, send=self.service.send, api_key=OPERATOR_KEY, minutes=self.minutes, clock=self.world.time.clock(),
            evidence=EvidenceSettings(issues), installer_update=InstallerUpdateScript(
                Path("harness"), REGION, TEMPLATE_URL, FakeInstallerScript(self.aws))))
        require_disposable_install(harness.aws, harness.stack.installation, context)
        return SoakRunner(harness, context, lambda _line: None).soak(plan)

    @staticmethod
    def _planned(number: int, name: str) -> PlannedInjection:
        fault = FAULTS[name.removesuffix("+")]
        overlapping = name.endswith("+")
        return PlannedInjection(number, fault.with_second_fault() if overlapping else fault, 0, overlapping)


def soak_lab(variant: StackVariant = StackVariant.STANDARD) -> SoakLab:
    return SoakLab(World(variant=variant))
