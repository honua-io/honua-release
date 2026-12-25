"""The HTTP side of the installs in the drill tests' in-memory account.

An installed server answers only while its service runs a task, from its own database, files and credentials.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from server_answer_shapes import PROTOCOL_PROBLEM, failure, problem

if TYPE_CHECKING:
    from cfn_drill_fakes import FakeAccount, Stack

CONNECTION_ID = "c0000000-0000-4000-8000-000000000001"
IMPORT_ID = "f0000000-0000-4000-8000-000000000001"
PUBLISH_ID = "b0000000-0000-4000-8000-000000000001"
IMPORT_SECONDS = 4


@dataclass
class Answer:
    status_code: int
    body: Any = None
    raw: bytes = b""

    @property
    def content(self) -> bytes:
        return self.raw or (b"" if self.body is None else json.dumps(self.body).encode())

    @property
    def headers(self) -> dict[str, str]:
        return {}

    def json(self) -> Any:
        return self.body


def wrapped(data: Any, status: int = 200) -> Answer:
    return Answer(status, {"success": True, "data": data})


def refused(status: int) -> Answer:
    return Answer(status, failure())


class FakeInstalls:
    """The HTTP side of every install in the account."""

    def __init__(self, account: FakeAccount) -> None:
        self._account = account
        self.queues_publishing = False
        self.before_answer: Callable[[Stack], None] = lambda _stack: None

    def send(self, method: str, url: str, **options: Any) -> Answer:
        assert options["allow_redirects"] is False and options["timeout"] > 0
        self._account.time.advance(0.1)
        parts = urlsplit(url)
        stack = self._account.stacks[parts.netloc.removesuffix(".example.invalid")]
        if stack.status == "DELETE_COMPLETE" or not stack.tasks:
            raise ConnectionError("no task answers")
        self.before_answer(stack)
        if parts.path == "/healthz/ready":
            return Answer(200, raw=b"Healthy")
        headers = options["headers"]
        if parts.path == "/api/v1/admin/auth/session":
            return Answer(200, {"isAuthenticated": headers["Cookie"].split("=", 1)[1] in stack.data.sessions})
        if headers.get("X-API-Key") not in stack.data.keys:
            return Answer(401, problem(401))
        return self._route(stack, (method, parts.path), options)

    def _route(self, stack: Stack, request: tuple[str, str], options: dict) -> Answer:
        method, path = request
        if path.startswith("/ogc/") and not stack.data.published:
            return Answer(404, problem(404, kind=PROTOCOL_PROBLEM))
        if path.startswith("/rest/") and not stack.data.published:
            return Answer(200, {"error": {"code": 404, "message": "Not Found", "details": []}})
        service = "/rest/services/restore_drill/FeatureServer"
        routes = (
            ("GET", "/api/v1/admin/(?:connections|api-keys)", lambda _: wrapped([])),
            ("POST", "/api/v1/admin/api-keys/([^/]+)/revoke", lambda found: self._revoke(stack, found[1])),
            ("POST", "/api/v1/admin/import/upload", lambda _: self._import(stack, options)),
            ("GET", f"/api/v1/admin/import/jobs/{IMPORT_ID}", lambda _: self._import_job(stack)),
            ("POST", f"/api/v1/admin/connections/{CONNECTION_ID}/layers", lambda _: self._publish(stack, options["json"])),
            ("GET", f"/api/v1/admin/connections/{CONNECTION_ID}/layers/jobs/{PUBLISH_ID}", lambda _: wrapped(
                {"jobId": PUBLISH_ID, "status": "Completed", "storageLayerId": 7})),
            ("GET", service, lambda _: Answer(200, {"layers": [{"id": 0}]})),
            ("GET", f"{service}/0/query", lambda _: Answer(200, {"objectIds": sorted(map(int, stack.data.features))})),
            ("GET", rf"{service}/[1-9]\d*/query", lambda _: Answer(
                200, {"error": {"code": 404, "message": "Layer not found", "details": []}})),
            ("POST", rf"{service}/0/(\d+)/addAttachment", lambda found: self._attach(stack, options)),
            ("GET", rf"{service}/0/\d+/attachments/(\d+)", lambda found: self._download(stack, found[1])),
            ("GET", "/ogc/features/collections/7/items", lambda _: Answer(
                200, {"type": "FeatureCollection", "features": list(stack.data.features.values())})),
            ("POST", "/ogc/features/collections/7/items", lambda _: self._create(stack, json.loads(options["data"]))),
            ("GET", r"/ogc/features/collections/7/items/(\d+)", lambda found: self._feature(stack, found[1])),
            ("DELETE", r"/ogc/features/collections/7/items/(\d+)", lambda found: self._delete(stack, found[1])))
        for verb, pattern, answer in routes:
            if verb == method and (found := re.fullmatch(pattern, path)):
                return answer(found)
        return Answer(404)

    @staticmethod
    def _feature(stack: Stack, feature_id: str) -> Answer:
        found = stack.data.features.get(feature_id)
        return Answer(200, found) if found else Answer(404, problem(404, kind=PROTOCOL_PROBLEM))

    @staticmethod
    def _revoke(stack: Stack, key_id: str) -> Answer:
        if key_id not in stack.data.keys.values():
            return refused(404)
        stack.data.keys = {key: known for key, known in stack.data.keys.items() if known != key_id}
        return wrapped({})

    def _import(self, stack: Stack, options: dict) -> Answer:
        for feature in json.loads(options["files"]["file"][1])["features"]:
            self._create(stack, feature)
        stack.data.imported_at = self._account.time.now + IMPORT_SECONDS
        return Answer(202, {"jobId": IMPORT_ID, "statusUrl": f"/api/v1/admin/import/jobs/{IMPORT_ID}"})

    def _is_imported(self, stack: Stack) -> bool:
        return stack.data.imported_at is not None and self._account.time.now >= stack.data.imported_at

    def _import_job(self, stack: Stack) -> Answer:
        done = self._is_imported(stack)
        return Answer(200, {"status": 2 if done else 1, "connectionId": CONNECTION_ID if done else None,
                            "schema": "public" if done else None, "physicalTableName": "restore_drill" if done else None})

    def _publish(self, stack: Stack, layer: dict) -> Answer:
        if not self._is_imported(stack):
            return refused(404)
        if stack.data.published:
            return refused(409)
        stack.data.published = True
        assert layer["supportsAttachments"] is True, "a layer takes attachments only when it is published with them"
        if self.queues_publishing:
            return wrapped({"jobId": PUBLISH_ID, "status": "Queued"}, 202)
        return wrapped({"storageLayerId": 7}, 201)

    @staticmethod
    def _create(stack: Stack, feature: dict) -> Answer:
        stack.data.last_feature += 1
        feature_id = str(stack.data.last_feature)
        stack.data.features[feature_id] = {**feature, "id": feature_id}
        return Answer(201, stack.data.features[feature_id])

    @staticmethod
    def _delete(stack: Stack, feature_id: str) -> Answer:
        del stack.data.features[feature_id]
        return Answer(204)

    @staticmethod
    def _attach(stack: Stack, options: dict) -> Answer:
        stack.files["attachments/native/one"] = options["files"]["attachment"][1]
        stack.data.attachments["1"] = "attachments/native/one"
        return Answer(200, {"addAttachmentResult": {"objectId": 1, "success": True}})

    @staticmethod
    def _download(stack: Stack, attachment: str) -> Answer:
        found = stack.files.get(stack.data.attachments[attachment])
        return Answer(404) if found is None else Answer(200, raw=found)
