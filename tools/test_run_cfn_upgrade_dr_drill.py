"""The drill's command line: the kept session, a failed run's evidence, and an exit code a workflow can trust."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from cfn_drill_fakes import OPERATOR_KEY, OPERATOR_SESSION, FakeAccount, install_template
from cfn_drill_stacks import Drill
from launch_stack_observations import ObservationError
from live_failure_stack import Journal
import run_cfn_upgrade_dr_drill as cli
from runs_itself_install import InstallConfig


@pytest.fixture
def drill(tmp_path):
    account = FakeAccount()
    config = InstallConfig(run_id="42", attempt="1", image="", harness_dir=tmp_path, journal_dir=tmp_path / "journal",
                           cfn_role_arn="arn:aws:iam::000000000000:role/HonuaGateCfn", admin_email="")
    return Drill(config, account, Journal(tmp_path / "journal" / cli.JOURNAL_FILE), account.time.clock())


@pytest.fixture
def signed_in(drill, monkeypatch):
    account = drill.aws
    account.templates["x"] = install_template()
    account.cloudformation_create_stack({
        "--stack-name": drill.name("source"), "--template-url": "x", "--tags": "[]",
        "--parameters": json.dumps([{"ParameterKey": "ServerImageUri", "ParameterValue": "server@sha256:1"}])})
    drill.journal.record("source", id="id", url=f"https://{drill.name('source')}.example.invalid")
    monkeypatch.setenv("HONUA_GATE_STACK_KEY", OPERATOR_KEY)
    for name in cli.OPERATOR_VARIABLES:
        monkeypatch.setenv(name, "operator")
    monkeypatch.setattr(cli, "http_sender", lambda: account.service.send)
    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(
        Session=lambda: SimpleNamespace(headers={}, cookies={cli.SESSION_COOKIE: OPERATOR_SESSION})))
    monkeypatch.setattr(cli, "sign_in_when_available", lambda _operator, open_stack: (open_stack(), "csrf"))
    monkeypatch.setattr(cli, "collect_install", lambda _aws, find, out: account.collected.append((find(), out.name)))
    account.collected = []
    return account


def test_the_operators_session_is_kept_once_the_source_accepts_it(drill, signed_in, tmp_path):
    cli.keep_session_step(drill, SimpleNamespace(session_file=tmp_path / "session"))
    assert (tmp_path / "session").read_text() == OPERATOR_SESSION


def test_a_session_the_source_refuses_is_not_kept(drill, signed_in, tmp_path):
    signed_in.stacks[drill.name("source")].data.sessions.clear()
    with pytest.raises(ObservationError, match="operator's session"):
        cli.keep_session_step(drill, SimpleNamespace(session_file=tmp_path / "session"))
    assert not (tmp_path / "session").exists()


def test_evidence_is_kept_of_the_stacks_that_exist(drill, signed_in, tmp_path):
    cli.evidence_step(drill, SimpleNamespace(out=tmp_path))
    assert signed_in.collected == [("id", "source")]


def test_a_step_that_fails_exits_1_and_names_no_account(monkeypatch, tmp_path, capsys):
    def fail(_drill, _args):
        raise ObservationError("arn:aws:iam::000000000000:role/x was refused")

    monkeypatch.setitem(cli.STEPS, "seed", fail)
    assert cli.main(["seed", "--run-id", "42", "--journal-dir", str(tmp_path)]) == 1
    error = capsys.readouterr().err
    assert "::error::drill seed: ObservationError" in error and "000000000000" not in error


def test_a_proof_without_measurements_is_not_written(tmp_path):
    manifest = tmp_path / "manifest.yaml"
    server = {"sha": "a" * 40, "digest": "sha256:" + "1" * 64, "platformDigests": {"arm64": "sha256:" + "2" * 64}}
    manifest.write_text(json.dumps({"components": {"honua-server": server}}))
    assert cli.main(["proof", "--run-id", "42", "--journal-dir", str(tmp_path / "none"), "--drill", "restore", "--manifest",
                     str(manifest), "--platform-lock-digest", "sha256:" + "3" * 64, "--out", str(tmp_path / "proof")]) == 1
    assert not (tmp_path / "proof").exists()
