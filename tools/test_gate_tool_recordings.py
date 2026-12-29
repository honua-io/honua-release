"""The gate tools read the recorded answers of a real server and those of the unit tests' stand-ins in the same way.

tools/replay_gate_tools.py makes the recordings and repeats the comparison against a running server.
"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import re

import pytest
import yaml

from drill_service import ServiceError
from gate_tool_replay.exchanges import Exchange, Recorder, Replay, differences, unseen_states
from gate_tool_replay.recordings import load
from gate_tool_replay.refused_input import SERVICE, UNKNOWN_LAYER, GateTarget
from gate_tool_replay.refusals import METHOD_NOT_ALLOWED
from gate_tool_replay.scenarios import SCENARIOS, UNKNOWN_ID, Install
from gate_tool_replay.standins import AHEAD_OF_THE_PINNED_SERVER, run_on_standin, standin_problems
from live_failure_suite.service_api import API_KEYS_PATH, ServiceApi
from live_failure_suite.waiting import Clock
import replay_gate_tools as cli
from security_gate.client import HttpResult, TargetConfig

ORIGIN = "https://recorded.example.invalid"
JOB_ID = "0b6e6f0a-3a52-4f0e-9a53-6d1f0d1f2a3b"


def stepped_clock() -> Clock:
    """A clock that a wait moves on, so that a replayed wait takes no time."""
    now = [0.0]
    return Clock(lambda: now[0], lambda seconds: now.__setitem__(0, now[0] + seconds))


def recorded_install(exchanges: list[Exchange]) -> Install:
    revoked = [item.path.split("/")[-2] for item in exchanges
               if item.path.startswith(API_KEYS_PATH) and item.path.endswith("/revoke") and UNKNOWN_ID not in item.path]
    return Install(ServiceApi(ORIGIN, "key", Replay(exchanges).send), stepped_clock(), "session", ("old", revoked[0] if revoked else ""),
                   lambda: nullcontext(recorded_gate_target(exchanges)))


def recorded_gate_target(exchanges: list[Exchange]) -> GateTarget:
    """The layer that was recorded, whose requests are answered as recorded."""
    replay = Replay(exchanges)

    def send(base_url, spec, **_options) -> HttpResult:
        answer = replay.send(spec.method, base_url + spec.path)
        return HttpResult(answer.status_code, answer.headers, answer.content, 0.0)

    def recorded(method: str, route: str) -> str:
        """The layer id in the first recorded request of this kind."""
        asked = (re.match(route, item.path) for item in exchanges if item.method == method and UNKNOWN_LAYER not in item.path)
        return next(found[1] for found in asked if found)

    items = r"/ogc/features/collections/([^/]+)/items"
    return GateTarget(TargetConfig(
        ORIGIN, "", "", service_name=SERVICE, layer_id=recorded("GET", items), write_layer_id=recorded("POST", items),
        featureserver_layer=recorded("GET", r"/rest/services/[^/]+/FeatureServer/([^/]+)/")), send)


@pytest.mark.parametrize("name", SCENARIOS)
def test_a_tool_reads_the_recorded_answers_as_it_read_the_server(name):
    recording = load(name)
    assert SCENARIOS[name](recorded_install(recording.exchanges)) == recording.reading


@pytest.mark.parametrize("name", SCENARIOS)
def test_a_tool_reads_the_stand_in_as_it_reads_the_server(name):
    assert run_on_standin(name)[0] == load(name).reading


@pytest.fixture(scope="module")
def recorded() -> list[Exchange]:
    return [item for name in SCENARIOS for item in load(name).exchanges]


@pytest.mark.parametrize("name", SCENARIOS)
def test_the_stand_in_answers_nothing_the_server_does_not(name, recorded):
    assert standin_problems(name, recorded) == []


def test_every_state_a_stand_in_gives_a_job_was_recorded(recorded):
    assert set().union(*(unseen_states(run_on_standin(name)[1], recorded) for name in SCENARIOS)) == set()


def test_the_routes_left_out_of_the_comparison_are_still_missing_from_the_server():
    left_out = [item for name in SCENARIOS for item in load(name).exchanges
                if AHEAD_OF_THE_PINNED_SERVER.fullmatch(f"{item.method} {item.path}")]
    assert left_out and {item.status for item in left_out} == {METHOD_NOT_ALLOWED}


SERVER = Exchange("GET", f"/jobs/{JOB_ID}", 200, {"data": {"id": JOB_ID, "rows": 3, "names": ["a"], "warnings": [], "table": None}})


@pytest.mark.parametrize(("standin", "problem"), [
    ({"status": 201}, "the server never answered so"),
    ({"path": "/other/1"}, "the server never answered so"),
    ({"body": {"id": JOB_ID}}, "body.id is not in the server's answer"),
    ({"body": {"data": {"id": "job-1"}}}, "body.data.id is str, the server's is a GUID"),
    ({"body": {"data": {"rows": "3"}}}, "body.data.rows is str, the server's is a number"),
    ({"body": {"data": {"table": "a"}}}, "body.data.table is str, the server's is NoneType"),
    ({"body": {"data": {"names": [1]}}}, "body.data.names[] is a number, the server's is str"),
    ({"body": {"data": {"warnings": ["a"]}}}, "body.data.warnings has items, the server's is empty"),
    ({"body": None}, "body is NoneType, the server's is dict"),
    ({"body": {"text": "<html/>"}}, "body is an XML html, the server's is dict"),
])
def test_an_answer_the_server_does_not_give_is_reported(standin, problem):
    ours = Exchange(**{"method": "GET", "path": f"/jobs/{UNKNOWN_ID}", "status": 200, "body": None, **standin})
    [found] = differences([ours], [SERVER])
    assert found.endswith(problem)


def test_an_answer_with_fewer_fields_and_other_values_is_no_difference():
    ours = Exchange("GET", f"/jobs/{UNKNOWN_ID}", 200, {"data": {"id": UNKNOWN_ID, "rows": 9, "names": []}})
    assert differences([ours], [SERVER]) == []


def test_a_job_is_compared_with_the_server_s_answer_in_the_same_state():
    running = Exchange("GET", "/jobs/1", 200, {"status": 1, "table": None})
    done = Exchange("GET", "/jobs/1", 200, {"status": 2, "table": "a"})
    early = Exchange("GET", "/jobs/1", 200, {"status": 1, "table": "a"})
    assert differences([running, done], [running, done]) == []
    assert differences([early], [running, done]) == ["GET /jobs/{id} 200: body.table is str, the server's is NoneType"]


def test_only_a_state_the_server_was_not_seen_in_is_left_out_of_the_comparison():
    queued, other = Exchange("GET", "/jobs/1", 200, {"status": "Queued"}), Exchange("GET", "/other", 200, {"status": "Queued"})
    done = Exchange("GET", "/jobs/1", 200, {"status": "Completed"})
    without_a_state = Exchange("GET", "/jobs/1", 200, {"rows": 3})
    assert unseen_states([queued, done, other, without_a_state], [done]) == {queued.kind}


def test_a_recording_holds_no_credential():
    recorder = Recorder()
    recorder.keep("POST", API_KEYS_PATH, (201, {"Set-Cookie": "s=secret"}, b'{"data": {"key": "minted-key", "keyPrefix": "minted-", "id": 1}}'))
    [written] = recorder.document({}, ["session"])["exchanges"]
    assert written["body"] == {"data": {"key": "recorded-key", "keyPrefix": "recorded-keyprefix", "id": 1}} and written["headers"] == {}
    recorder.keep("GET", "/echo", (200, {}, b'{"note": "the key was minted-key"}'))
    with pytest.raises(ValueError, match="holds a credential"):
        recorder.document({}, [])


def test_a_request_that_was_never_recorded_is_not_answered():
    with pytest.raises(AssertionError, match="never recorded: GET /other"):
        ServiceApi(ORIGIN, "key", Replay([SERVER]).send).request("GET", "/other")


def test_a_recorded_refusal_is_a_refusal_to_the_tool():
    refusal = Exchange("GET", "/jobs", 404, {"success": False, "message": "not found"})
    with pytest.raises(ServiceError, match="answered 404"):
        ServiceApi(ORIGIN, "key", Replay([refusal]).send).request("GET", "/jobs")


@pytest.fixture
def check(monkeypatch, capsys):
    """The `check` command against a server that answers as recorded, less what the test changes."""
    def run(change=lambda _name, reading, exchanges: (reading, exchanges)):
        def recorded_run(name, _install):
            recording, recorder = load(name), Recorder()
            reading, recorder.exchanges = change(name, dict(recording.reading), list(recording.exchanges))
            return reading, recorder

        monkeypatch.setenv("HONUA_ADMIN_PASSWORD", "password")
        monkeypatch.setattr(cli, "live_install", lambda *_: None)
        monkeypatch.setattr(cli, "recorded_run", recorded_run)
        return cli.main(["check", "--cafile", "ca.crt"]), capsys.readouterr().out
    return run


def test_the_check_passes_a_server_that_answers_as_recorded(check):
    assert check() == (0, f"check: {len(SCENARIOS)} scenarios, 0 problems\n")


def test_the_check_fails_when_a_tool_reads_something_else(check):
    status, out = check(lambda name, reading, exchanges: ({**reading, "ready": 503} if name == "drilled-install" else reading, exchanges))
    assert status == 1 and "::error::drilled-install: the tool reads" in out and ", 1 problems" in out


def test_the_check_fails_when_a_stand_in_no_longer_answers_like_the_server(check):
    status, out = check(lambda _name, reading, exchanges: (reading, [item for item in exchanges if item.status != 202]))
    assert status == 1 and "202 : the server never answered so" in out


def test_a_scenario_the_server_refuses_fails_the_check_and_the_others_still_run(check):
    def refuse_one(name, reading, exchanges):
        if name == "probe-layer":
            raise ServiceError("GET /jobs answered 500", 500)
        return reading, exchanges

    status, out = check(refuse_one)
    assert status == 1 and "::error::probe-layer: ServiceError: GET /jobs answered 500" in out and ", 1 problems" in out


def test_a_running_server_is_checked_every_day():
    workflow = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/replay-gate-tools.yml").read_text())
    steps = workflow["jobs"]["replay"]["steps"]
    boot, check = (next(index for index, step in enumerate(steps) if text in step.get("run", ""))
                   for text in ("boot.sh up", "replay_gate_tools.py check"))
    assert boot < check and "continue-on-error" not in steps[check]
    assert workflow[True]["schedule"]
