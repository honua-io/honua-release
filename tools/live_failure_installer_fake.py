"""The installer's update script as the suite sees it: a command that leaves a change set, or refuses."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

from tools.live_failure_fakes import ALARMS, REGION, STACK_ID, STACK_NAME, FakeAws, alarm_arn

TEMPLATE_URL = "https://honua-gate-templates.s3.us-east-1.amazonaws.com/templates/1/ephemeral-test-stack.yaml"
RELEASE_ALARMS = (ALARMS["OpsAlarmTarget5xx"], ALARMS["OpsAlarmEdge5xx"])
ALARM_REFUSAL = 11


def installer_triggers() -> dict[str, Any]:
    return {"RollbackTriggers": [{"Arn": alarm_arn(name), "Type": "AWS::CloudWatch::Alarm"} for name in RELEASE_ALARMS],
            "MonitoringTimeInMinutes": 10}


@dataclass
class FakeInstallerScript:
    """A test bends the triggers it sets, or makes it refuse."""

    aws: FakeAws
    rollback: dict[str, Any] = field(default_factory=installer_triggers)
    refusal: str = ""
    commands: list[list[str]] = field(default_factory=list)

    def __call__(self, command: list[str], **_options: Any) -> CompletedProcess:
        self.commands.append(command)
        script, allowance, region, stack_name, template, parameters_file, tags_file = command
        assert Path(script).is_absolute() and script.endswith("/aws/scripts/create-launch-stack-change-set.sh")
        assert (allowance, region, stack_name, template) == (
            "--disposable-gate-stack", REGION, STACK_NAME, TEMPLATE_URL)
        parameters, tags = (json.loads(Path(name).read_text(encoding="utf-8")) for name in (parameters_file, tags_file))
        self._require_nothing_dropped(parameters, tags)
        if self.refusal:
            return CompletedProcess(command, 1, "", self.refusal)
        if "ALARM" in (self.aws.world.alarms[name] for name in RELEASE_ALARMS):
            return CompletedProcess(command, ALARM_REFUSAL, "", "a release alarm is in ALARM")
        name = f"honua-review-{len(self.commands)}"
        self.aws.updates.change_sets[name] = {
            "overrides": {item["ParameterKey"]: item["ParameterValue"] for item in parameters if "ParameterValue" in item},
            "rollback": self.rollback}
        change_set_id = f"{STACK_ID.split(':stack/')[0]}:changeSet/{name}/33333333-cccc"
        return CompletedProcess(command, 0, json.dumps({"Id": change_set_id, "StackId": STACK_ID}), "")

    def _require_nothing_dropped(self, parameters: list[dict[str, Any]], tags: list[dict[str, str]]) -> None:
        """CloudFormation resets a parameter left out to its default and removes a tag left out."""
        [stack] = self.aws.cloudformation_describe_stacks({"--stack-name": STACK_NAME}, [])["Stacks"]
        assert sorted(item["ParameterKey"] for item in parameters) == sorted(
            item["ParameterKey"] for item in stack["Parameters"])
        assert tags == [tag for tag in stack["Tags"] if not tag["Key"].startswith("aws:")]
