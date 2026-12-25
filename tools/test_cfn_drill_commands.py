"""Both drills as the workflow runs them: every command once, with its own arguments, in the order of its steps."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
from types import SimpleNamespace

import pytest
import yaml

from booted_restore_proof import build_booted_receipts
from cfn_drill_fakes import OPERATOR_KEY, OPERATOR_KEY_ID, OPERATOR_SESSION, install_template
from cfn_drill_stacks import stack_names
from cfn_upgrade_proof import UpgradePath, build_upgrade_receipts
import run_cfn_upgrade_dr_drill as cli
from test_cfn_drill_runs import CANDIDATE, NEW_KEY, PRIOR, REPOSITORY, account, installer_checkout  # noqa: F401 - account is a fixture

WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/produce-cfn-upgrade-dr-proof.yml"
SCRIPT = "tools/run_cfn_upgrade_dr_drill.py "
OTHER_DRILL = {"restore": "upgrade", "upgrade": "restore"}
INSTALLED = {"restore": ("harness", CANDIDATE.arm64_digest), "upgrade": ("earlier-harness", PRIOR)}


def commands(job: dict, drill: str) -> list[list[str]]:
    """What a job of a successful drill calls, with the values the workflow gives its variables."""
    skipped = (f"== '{OTHER_DRILL[drill]}'", "needs.drill.result != 'success'")
    lines = [line for step in job["steps"] if not any(text in str(step.get("if", "")) for text in skipped)
             for line in step.get("run", "").splitlines() if SCRIPT in line]
    return [shlex.split(os.path.expandvars(re.sub(r"\$\{\{.*?\}\}", INSTALLED[drill][0], line.split(SCRIPT, 1)[1])))
            for line in lines]


@pytest.fixture
def lane(account, tmp_path, monkeypatch):  # noqa: F811
    """The jobs' environment: both installer checkouts, a signed-in operator and an account that keeps no real time."""
    account.upgrade_path = UpgradePath(
        PRIOR, installer_checkout(tmp_path / "earlier-harness", install_template(RetiredSetting="old")),
        installer_checkout(tmp_path / "harness", install_template(NewSetting="on")))
    server = {"sha": CANDIDATE.server_sha, "digest": CANDIDATE.server_digest,
              "platformDigests": {"arm64": CANDIDATE.arm64_digest}}
    (tmp_path / "platform-manifest.yaml").write_text(json.dumps({"components": {"honua-server": server}}))
    environment = {
        "RUNNER_TEMP": str(tmp_path), "GITHUB_ENV": str(tmp_path / "env"), "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "HONUA_GATE_ADMIN_EMAIL": "ops@example.invalid",
        "HONUA_GATE_CFN_ROLE_ARN": "arn:aws:iam::000000000000:role/HonuaGateCfn", "HONUA_GATE_STACK_KEY": OPERATOR_KEY,
        "HONUA_DRILL_SOURCE_KEY": OPERATOR_KEY, "HONUA_DRILL_SOURCE_KEY_ID": OPERATOR_KEY_ID,
        "HONUA_DRILL_CANDIDATE_IMAGE": REPOSITORY + CANDIDATE.arm64_digest,
        "LOCK_DIGEST": CANDIDATE.platform_lock_digest, **dict.fromkeys(cli.OPERATOR_VARIABLES, "operator")}
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "AwsCliAdapter", lambda _config: account)
    monkeypatch.setattr(cli, "Clock", account.time.clock)
    monkeypatch.setattr(cli, "http_sender", lambda: account.service.send)
    monkeypatch.setattr(cli, "sign_in_when_available", lambda _operator, open_stack: (open_stack(), "csrf"))
    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(
        Session=lambda: SimpleNamespace(headers={}, cookies={cli.SESSION_COOKIE: OPERATOR_SESSION})))
    return account


@pytest.mark.parametrize("drill", INSTALLED)
def test_the_workflow_s_commands_end_in_a_proof_its_verifier_accepts(lane, tmp_path, monkeypatch, drill):
    monkeypatch.setenv("DRILL", drill)
    monkeypatch.setenv("HONUA_DRILL_IMAGE", REPOSITORY + INSTALLED[drill][1])
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    for arguments in commands(jobs["drill"], drill):
        if arguments[0] == "verify-restored":
            mint_key_on_the_restored_server(lane, monkeypatch)
        assert cli.main(arguments) == 0, arguments
    shutil.rmtree(tmp_path / "gate-stack")
    shutil.copytree(tmp_path / "drill-measurements", tmp_path / "gate-stack")
    for arguments in commands(jobs["teardown"], drill):
        assert cli.main(arguments) == 0, arguments
    proof = json.loads((tmp_path / "proof" / cli.PROOF_FILE).read_text())
    assert build_booted_receipts(proof, CANDIDATE) if drill == "restore" else build_upgrade_receipts(
        proof, CANDIDATE, lane.upgrade_path)


def mint_key_on_the_restored_server(lane, monkeypatch) -> None:
    lane.stacks[stack_names("42")["restored"]].data.keys[NEW_KEY] = "a restored key"
    monkeypatch.setenv("HONUA_GATE_STACK_KEY", NEW_KEY)
