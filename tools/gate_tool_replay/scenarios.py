"""What each tool asks of an installed server, made with the tool's own functions.

A scenario returns what the tool read out of the answers, without ids, so that two servers can be compared by it."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
import io
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from drill_service import (
    LAYER_NAME,
    create_layer,
    key_is_accepted,
    read_attachment,
    read_live_features,
    revoke_key,
    session_is_accepted,
    wait_ready,
    write_and_read_back,
)
from live_failure_suite.credential_rotation import CredentialRotation
from live_failure_suite.probe_layer import ProbeLayer, import_job_path, imported_table, published_collection, start_publishing, submit_import
from live_failure_suite.procedures import ChangeSetProcedure
from live_failure_suite.service_api import API_KEYS_PATH, CONNECTIONS_PATH, IMPORT_JOBS_PATH, ServiceApi
from live_failure_suite.waiting import Clock, Deadline
from live_failure_suite.worker_job import ImportJob, WorkerKilledMidJob, job_rows

from .exchanges import Recorder
from .refusals import drop, refusal
from .refused_input import GateTarget, read_refusals

LIMIT_SECONDS = 1800.0
# The server publishes a table of more than 10,000 rows in a background job.
BACKGROUND_ROWS = 10_001
# Enough to be still running when the cancellation arrives.
CANCELLED_ROWS = 1_000_000
UNKNOWN_FEATURE = "999999"
UNKNOWN_ID = "00000000-0000-4000-8000-000000000000"


@dataclass(frozen=True)
class Install:
    """One server as a tool sees it: its API, a session of a person, and an old key with its id."""

    api: ServiceApi
    clock: Clock
    session: str = ""
    old_key: tuple[str, str] = ("", "")
    gate_target: Callable[[], AbstractContextManager[GateTarget]] | None = None

    def deadline(self) -> Deadline:
        return Deadline.after(self.clock, LIMIT_SECONDS)


def probe_layer(install: Install) -> dict[str, Any]:
    layer = ProbeLayer(install.api, "replay_probe")
    layer.create(install.deadline())
    transport = layer.transport()
    record = {"probeId": "replay", "writtenAt": "2027-01-05T00:00:00Z"}
    transport.write_record("one", record)
    stored = transport.read_record("one")
    layer._feature_ids["lost"] = UNKNOWN_FEATURE
    reading = {"stored": stored, "lost": transport.read_record("lost")}
    refusal(lambda: install.api.request("DELETE", layer._table.path))
    drop(layer.remove)
    return reading


def background_import(install: Install) -> dict[str, Any]:
    """The worker case's import of one table, its publication, its count and its removal."""
    api = install.api
    case = _worker_case(install)
    job = _queued_import(install, ("replay_rows", BACKGROUND_ROWS))
    place_before_the_end = []

    def ended() -> bool:
        job.refresh(api)
        if not job.is_over:
            place_before_the_end.append(bool(job.state.get("physicalTableName")))
        return job.is_over

    install.deadline().wait_until(ended, (LIMIT_SECONDS, "the import to end"))
    cancelled_too_late = refusal(lambda: api.request("POST", f"{job.path}/cancel"))
    table = imported_table(job.state)
    layer = {"layerName": job.table, "serviceName": job.table, "srid": 4326}
    job.publication = start_publishing(api, table, layer)
    in_background = "/jobs/" in job.publication.path
    WorkerKilledMidJob._wait_for(case, job.publication, (LIMIT_SECONDS, "the publication to end"))
    collection = published_collection(job.publication)
    install.deadline().wait_until(lambda: WorkerKilledMidJob._count(case, collection, job, (404,)), (LIMIT_SECONDS, "a count"))
    reading = {
        "status": job.status, "rowsDone": job.rows_done, "publishedInBackground": in_background,
        "cancelledTooLate": cancelled_too_late,
        "publishedRows": job.published_rows, "placeNamedEarly": any(place_before_the_end),
        "publishedTwice": refusal(lambda: start_publishing(api, table, layer)),
        "tableListed": WorkerKilledMidJob._table_exists(case, job),
        "attemptsLost": len(WorkerKilledMidJob._job_facts(case, job)) - 1}
    WorkerKilledMidJob._remove_service(case, job)
    drop(lambda: api.request("DELETE", table.path))
    refusal(lambda: api.request("DELETE", table.path))
    return {**reading, "removedTwice": refusal(lambda: WorkerKilledMidJob._remove_service(case, job))}


def cancelled_import(install: Install) -> dict[str, Any]:
    case = _worker_case(install)
    job = _queued_import(install, ("replay_cancelled", CANCELLED_ROWS))
    WorkerKilledMidJob._cancel(case, job)
    WorkerKilledMidJob._wait_for(case, job, (LIMIT_SECONDS, "a cancelled import to end"))
    unknown = import_job_path(UNKNOWN_ID)
    return {"status": job.status,
            "unknownJob": refusal(lambda: install.api.request("GET", unknown)),
            "unknownJobCancelled": refusal(lambda: install.api.request("POST", f"{IMPORT_JOBS_PATH}/{UNKNOWN_ID}/cancel")),
            "unknownPublication": refusal(lambda: install.api.request(
                "GET", f"{CONNECTIONS_PATH}/{_import_connection(install)}/layers/jobs/{UNKNOWN_ID}"))}


def rotated_key(install: Install) -> dict[str, Any]:
    harness = SimpleNamespace(api=install.api, clock=install.clock, aws=None, stack=None, deadline=None)
    case = CredentialRotation(harness, None, SimpleNamespace(client_token="replay"))
    with patch.object(ChangeSetProcedure, "prepare"):
        case.prepare()
    case._revoke_probe_key()
    return {"rejected": case._probe_key_is_rejected(), "requestNamed": bool(case.refused_request),
            "unknownKey": refusal(lambda: install.api.request("POST", f"{API_KEYS_PATH}/{UNKNOWN_ID}/revoke")),
            "inboxIsAList": isinstance(install.api.findings().entries, list)}


def drilled_install(install: Install) -> dict[str, Any]:
    """Everything the restore drill asks of the source and of the restored install."""
    api = install.api
    key, key_id = install.old_key
    ready = wait_ready(api, install.clock)
    layer = create_layer(api, install.clock)
    count, before = read_live_features(api, layer)
    reading = {"ready": ready, "features": count, "attachment": read_attachment(api, layer),
               "written": write_and_read_back(api, layer), "sameAfterwards": read_live_features(api, layer) == (count, before),
               "session": session_is_accepted(api, install.session), "unknownSession": session_is_accepted(api, "unknown"),
               "oldKey": key_is_accepted(api.with_key(key)),
               "refusedInTheBody": _count_refusal(api, layer.collection)}
    revoke_key(api, key_id)
    return {**reading, "oldKeyRevoked": key_is_accepted(api.with_key(key)),
            "unknownKeyId": refusal(lambda: revoke_key(api, UNKNOWN_ID))}


def refused_input(install: Install) -> dict[str, Any]:
    with install.gate_target() as target:
        return read_refusals(target)


def _count_refusal(api: ServiceApi, layer_id: str) -> int:
    """The code FeatureServer refuses a layer of another service with; the refusal itself arrives as HTTP 200."""
    query = f"/rest/services/{LAYER_NAME}/FeatureServer/{layer_id}/query?where=1%3D1&returnCountOnly=true&f=json"
    return api.request("GET", query).get("error", {}).get("code", 0)


def _worker_case(install: Install) -> SimpleNamespace:
    """The parts of the worker case that only talk to the service."""
    case = SimpleNamespace(harness=SimpleNamespace(api=install.api, clock=install.clock, deadline=install.deadline()))
    case._has_ended = lambda job: WorkerKilledMidJob._has_ended(case, job)
    return case


def _queued_import(install: Install, upload: tuple[str, int]) -> ImportJob:
    table, rows = upload
    install.api.request("GET", CONNECTIONS_PATH)
    job_id = submit_import(install.api, table, (f"{table}.csv", io.BytesIO("".join(job_rows(rows)).encode("ascii")), "text/csv"))
    return ImportJob(import_job_path(job_id), table=table, queued=install.clock.monotonic())


def _import_connection(install: Install) -> str:
    return next(item["connectionId"] for item in install.api.request("GET", CONNECTIONS_PATH) if item["name"] == "Imported data")


LIVE_SUITE = {"probe-layer": probe_layer, "background-import": background_import,
              "cancelled-import": cancelled_import, "rotated-key": rotated_key}
DRILL = {"drilled-install": drilled_install}
SECURITY_GATE = {"refused-input": refused_input}
SCENARIOS: dict[str, Callable[[Install], dict[str, Any]]] = {**LIVE_SUITE, **DRILL, **SECURITY_GATE}


def recorded_run(name: str, install: Install) -> tuple[dict[str, Any], Recorder]:
    """What the tool read, and the answers it read it from."""
    recorder = Recorder()
    api = ServiceApi(install.api.origin, install.api.api_key, recorder.sending(install.api.send))

    @contextmanager
    def gate_target():
        with install.gate_target() as target:
            yield replace(target, send=recorder.sending_specs(target.send))

    return SCENARIOS[name](replace(install, api=api, gate_target=gate_target)), recorder
