from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import clients_through_waf as run
import waf_readers as readers
from waf_readers import Reading, Target

KEY = "s3cr3t-key-value"
AGENT_KEY = "s3cr3t-agent-value"
ORIGIN = "https://stack.example.test"
FIXTURE = {"features": [{}, {}, {}]}


def target(tmp_path: Path) -> Target:
    return Target(ORIGIN, KEY, AGENT_KEY, "42", "waf_svc", {}, tmp_path)


class FakeResources:
    def __init__(self, leftovers: list[str] | None = None, publish_error: Exception | None = None):
        self.leftovers = leftovers or []
        self.publish_error = publish_error
        self.removed = False

    def import_geojson(self, suffix: str, collection: dict) -> dict:
        if self.publish_error:
            raise self.publish_error
        return {"physicalTableName": suffix}

    def name(self, suffix: str) -> str:
        return f"waf_{suffix}"

    def publish(self, imported: dict, request) -> SimpleNamespace:
        return SimpleNamespace(catalog_id=42, service=request.service)

    def create_key(self, suffix: str, permissions: list[str]) -> tuple[str, str]:
        assert "agent" in permissions
        return f"id-{suffix}", AGENT_KEY

    def remove_all(self) -> list[str]:
        self.removed = True
        return self.leftovers


@pytest.fixture
def stack(monkeypatch):
    def install(resources: FakeResources, reader_table) -> FakeResources:
        monkeypatch.setattr(run, "StackClient", lambda *args: None)
        monkeypatch.setattr(run, "RoundResources", lambda *args: resources)
        monkeypatch.setattr(run, "READERS", reader_table)
        return resources
    return install


def counting(count: int, forbidden: int = 0):
    return lambda _target: Reading("fake 1.0", count, forbidden)


def broken(_target):
    raise RuntimeError(f"HTTP 403 Forbidden for key {KEY}")


def test_target_builds_ogc_feature_urls(tmp_path):
    assert target(tmp_path).landing_url == f"{ORIGIN}/ogc/features"
    assert target(tmp_path).collection_url == f"{ORIGIN}/ogc/features/collections/42"


@pytest.mark.parametrize("url", ["http://stack.example.test", "https://stack.example.test/api", "stack", ""])
def test_stack_origin_refuses_anything_but_a_bare_https_origin(url):
    with pytest.raises(run.HarnessError):
        run.stack_origin(url)


def test_stack_origin_drops_a_trailing_slash():
    assert run.stack_origin("https://stack.example.test/") == ORIGIN


def test_forbidden_lines_are_counted():
    output = "ERROR 1: HTTP error code : 403\nok line\nserver replied: Forbidden\n4030 rows"
    assert readers.count_forbidden(output) == 2


def test_redaction_reaches_every_nested_string():
    document = {"readers": [{"detail": f"url=x key={KEY}"}], "note": KEY, "count": 3}
    cleaned = run.redacted(document, KEY)
    assert KEY not in json.dumps(cleaned)
    assert cleaned["count"] == 3


def test_check_passes_only_on_oracle_count_and_no_403():
    assert run.reader_check("gdal", Reading("GDAL 3.8", 3), 3)["status"] == "pass"
    assert run.reader_check("gdal", Reading("GDAL 3.8", 2), 3)["status"] == "fail"
    assert run.reader_check("gdal", Reading("GDAL 3.8", 3, forbidden=1), 3)["status"] == "fail"
    assert run.reader_check("gdal", Reading("GDAL 3.8", None), 3)["status"] == "fail"


def test_a_raising_reader_fails_alone_and_cleanup_runs(stack, tmp_path):
    resources = stack(FakeResources(), (("first", broken), ("second", counting(3))))
    document, readers_ran = run.certify(run.StackAccess(ORIGIN, KEY), {}, FIXTURE)
    statuses = {check["id"]: check["status"] for check in document["readers"]}
    assert readers_ran and resources.removed
    assert statuses == {"first": "fail", "second": "pass"}
    assert document["readers"][0]["forbidden403"] == 1
    assert document["checks"] == {"total": 3, "failed": 1}


def test_cleanup_leftovers_are_a_failed_check(stack):
    stack(FakeResources(leftovers=["layer 42: 500"]), (("only", counting(3)),))
    document, _ = run.certify(run.StackAccess(ORIGIN, KEY), {}, FIXTURE)
    assert document["cleanup"]["status"] == "fail"
    assert document["checks"] == {"total": 2, "failed": 1}


def test_publish_failure_fails_every_reader_and_still_cleans_up(stack):
    resources = stack(FakeResources(publish_error=AssertionError("import refused")), (("a", counting(3)), ("b", counting(3))))
    document, readers_ran = run.certify(run.StackAccess(ORIGIN, KEY), {}, FIXTURE)
    assert not readers_ran and resources.removed
    assert document["checks"] == {"total": 3, "failed": 2}
    assert all("import refused" in check["detail"] for check in document["readers"])


def test_result_file_never_holds_the_key(stack, tmp_path):
    stack(FakeResources(), (("leaky", broken),))
    document, _ = run.certify(run.StackAccess(ORIGIN, KEY), {}, FIXTURE)
    out = tmp_path / "result.json"
    run.write_result(out, document, KEY)
    assert KEY not in out.read_text()
    assert json.loads(out.read_text())["schema"] == run.SCHEMA


def test_missing_inputs_write_an_all_failed_result_and_exit_nonzero(monkeypatch, tmp_path):
    monkeypatch.delenv(run.URL_ENV, raising=False)
    monkeypatch.delenv(readers.KEY_ENV, raising=False)
    out = tmp_path / "result.json"
    assert run.main(["--manifest", str(tmp_path / "missing.yaml"), "--out", str(out)]) == 1
    document = json.loads(out.read_text())
    assert document["checks"]["failed"] == len(run.READERS)
    assert document["oracle"] == 7


def test_child_reading_takes_the_last_json_line():
    proc = subprocess.CompletedProcess([], 0, stdout='log\n{"count": 7, "client": "QGIS 3.34"}\n', stderr="")
    assert readers.child_reading(proc, "QGIS") == Reading("QGIS 3.34", 7, 0)


def test_child_failure_keeps_forbidden_evidence():
    proc = subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP error code : 403\n")
    reading = readers.child_reading(proc, "GDAL")
    assert (reading.count, reading.forbidden) == (None, 1)


class FakeResponse:
    def __init__(self, status: int, body: dict):
        self.status_code, self.ok, self.body, self.text = status, status < 400, body, json.dumps(body)
        self.request = SimpleNamespace(headers={"User-Agent": "python-requests/2.x"})

    def json(self) -> dict:
        return self.body


class FakeSession:
    def __init__(self, pages: list[FakeResponse]):
        self.pages, self.headers_seen = pages, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url: str, headers: dict, timeout: int) -> FakeResponse:
        self.headers_seen.append(headers)
        return self.pages.pop(0)


def page(count: int, next_href: str | None = None) -> FakeResponse:
    links = [{"rel": "next", "href": next_href}] if next_href else []
    return FakeResponse(200, {"features": [{}] * count, "links": links})


def test_requests_reader_follows_next_links_with_its_default_agent(monkeypatch, tmp_path):
    session = FakeSession([page(4, f"{ORIGIN}/ogc/features/collections/42/items?offset=4"), page(3)])
    monkeypatch.setattr(readers.requests, "Session", lambda: session)
    reading = readers.read_requests(target(tmp_path))
    assert (reading.count, reading.forbidden, reading.user_agent) == (7, 0, "python-requests/2.x")
    assert all(set(headers) == {"X-API-Key"} for headers in session.headers_seen)


def test_requests_reader_counts_403_and_never_leaves_the_origin(monkeypatch, tmp_path):
    monkeypatch.setattr(readers.requests, "Session", lambda: FakeSession([FakeResponse(403, {})]))
    assert readers.read_requests(target(tmp_path)).forbidden == 1
    monkeypatch.setattr(readers.requests, "Session", lambda: FakeSession([page(4, "https://elsewhere.test/items")]))
    reading = readers.read_requests(target(tmp_path))
    assert reading.count is None and "left the stack origin" in reading.detail


def test_the_mcp_client_presents_the_agent_key_and_its_value_is_redacted(stack, monkeypatch):
    opened = []

    class Session:
        def __init__(self, _command, url, env):
            opened.append((url, env))
            raise OSError(f"refused {env['HONUA_API_KEY']}")

    monkeypatch.setattr(readers, "installed_node", lambda _target: (Path("/unused"), ""))
    monkeypatch.setattr(readers.installed_clients()._terminal_probes(), "McpProxySession", Session)
    stack(FakeResources(), (("node-mcp", readers.read_mcp),))
    document, _ = run.certify(run.StackAccess(ORIGIN, KEY), {"honua-mcp-server": {"package": "p", "version": "1"}}, FIXTURE)
    assert opened == [(f"{ORIGIN}/mcp", {"HONUA_API_KEY": AGENT_KEY})]
    assert AGENT_KEY not in json.dumps(document)
