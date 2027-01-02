"""Runs the installer's own update script, as a customer does, up to the change set it leaves for review."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Callable

from launch_stack_aws import AwsCommandError, parse_aws_error_code, public_text, refusal_in

from .aws_calls import INSTALLER_UPDATE_SCRIPT

UPDATE_SCRIPT = Path("aws/scripts/create-launch-stack-change-set.sh")
SCRIPT_TIMEOUT_SECONDS = 300
CHANGE_SET_ID_RE = re.compile(r"^arn:aws[a-z-]*:cloudformation:[a-z0-9-]+:[0-9]{12}:changeSet/([^/]+)/[^/]+$")


@dataclass(frozen=True)
class UpdateRequest:
    stack_name: str
    parameters: tuple[dict[str, Any], ...]
    tags: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class InstallerUpdateScript:
    """The script alone chooses the rollback triggers. The suite only reads back what it chose."""

    harness: Path
    region: str
    template_url: str
    run: Callable[..., Any] = subprocess.run

    def __call__(self, request: UpdateRequest) -> str:
        """Create a change set for the test stack and return its name."""
        with TemporaryDirectory() as folder:
            parameters, tags = Path(folder, "parameters.json"), Path(folder, "tags.json")
            parameters.write_text(json.dumps(request.parameters), encoding="utf-8")
            tags.write_text(json.dumps(request.tags), encoding="utf-8")
            command = [str((self.harness / UPDATE_SCRIPT).resolve()), "--disposable-gate-stack", self.region,
                       request.stack_name, self.template_url, str(parameters), str(tags)]
            try:
                completed = self.run(
                    command, capture_output=True, text=True, timeout=SCRIPT_TIMEOUT_SECONDS, check=False)
            except subprocess.TimeoutExpired as error:
                raise TimeoutError("the installer's update script timed out") from error
        if completed.returncode != 0:
            raise AwsCommandError(
                f"the installer's update script ended with exit code {completed.returncode}: "
                f"{public_text(completed.stderr)}",
                parse_aws_error_code(completed.stderr), refusal_in(completed.stderr, INSTALLER_UPDATE_SCRIPT))
        return _change_set_name(completed.stdout)


def _change_set_name(output: str) -> str:
    try:
        match = CHANGE_SET_ID_RE.fullmatch(json.loads(output)["Id"])
    except (KeyError, TypeError, ValueError):
        match = None
    if match is None:
        raise RuntimeError("the installer's update script named no change set")
    return match[1]
