#!/usr/bin/env python3
"""Certify that every customer client reads a freshly published layer through the stack's CDN and WAF.

Publishes a fixture layer with a known feature count, has GDAL, PyQGIS, python-requests, the pinned
Python SDK, the pinned JS SDK and the pinned MCP proxy read it at the public origin with their own
default user agents, then removes what it published. Writes one result document with one check
per reader plus cleanup.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, NamedTuple

import yaml

import waf_readers as readers
from waf_readers import Reading, Target

sys.path.insert(0, str(readers.ROOT / "e2e" / "live-round"))
sys.path.insert(0, str(readers.ROOT / "tools"))
from agent_key import READING_AGENT_GRANTS  # noqa: E402
from gate_stack_session import SessionError, stack_origin as gate_stack_origin  # noqa: E402
from live_stack import PublishRequest, RoundResources, StackClient  # noqa: E402

SCHEMA = "honua.clients-through-waf-result/v1"
URL_ENV = "HONUA_GATE_STACK_URL"
FIXTURE = readers.HERE / "fixture.geojson"
ADMIN_AGENT = "honua-clients-through-waf/1"
LAYER_NAME = "wafpts"
REDACTED = "[redacted]"
READERS: tuple[tuple[str, Callable[[Target], Reading]], ...] = (
    ("gdal", readers.read_gdal),
    ("pyqgis", readers.read_pyqgis),
    ("python-requests", readers.read_requests),
    ("python-sdk", readers.read_python_sdk),
    ("node-js-sdk", readers.read_js_sdk),
    ("node-mcp", readers.read_mcp),
)


class HarnessError(RuntimeError):
    """The harness could not reach the point where readers run."""


class StackAccess(NamedTuple):
    origin: str
    key: str


def stack_origin(url: str) -> str:
    try:
        return gate_stack_origin(url)
    except SessionError as error:
        raise HarnessError(f"{URL_ENV}: {error}") from error


def load_pins(manifest: Path) -> dict[str, Any]:
    try:
        return yaml.safe_load(manifest.read_text())["clientArtifacts"]
    except (OSError, yaml.YAMLError, KeyError, TypeError) as error:
        raise HarnessError(f"cannot read client pins from {manifest}: {error}") from error


def redacted(value: Any, secret: str) -> Any:
    """The value with every occurrence of secret removed from every string inside it."""
    if isinstance(value, str):
        return value.replace(secret, REDACTED) if secret else value
    if isinstance(value, dict):
        return {key: redacted(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [redacted(item, secret) for item in value]
    return value


def reader_check(reader_id: str, reading: Reading, oracle: int) -> dict[str, Any]:
    passed = reading.count == oracle and reading.forbidden == 0
    return {"id": reader_id, "client": reading.client, "userAgent": reading.user_agent,
            "forbidden403": reading.forbidden, "featureCount": reading.count, "expectedCount": oracle,
            "status": "pass" if passed else "fail", "detail": reading.detail[-readers.DETAIL_CHARS:]}


def run_reader(entry: tuple[str, Callable[[Target], Reading]], target: Target, oracle: int) -> dict[str, Any]:
    """One reader's check; a reader that raises fails its own check and never stops the others."""
    reader_id, reader = entry
    try:
        reading = reader(target)
    except Exception as error:  # noqa: BLE001 - every client failure is an observation
        message = f"{type(error).__name__}: {error}"
        reading = Reading("unresolved", None, readers.count_forbidden(message), detail=message)
    return reader_check(reader_id, reading, oracle)


def failed_readers(oracle: int, reason: str) -> list[dict[str, Any]]:
    return [reader_check(reader_id, Reading("not run", None, detail=reason), oracle) for reader_id, _ in READERS]


def cleanup_check(resources: RoundResources | None) -> dict[str, Any]:
    if resources is None:
        return {"id": "cleanup", "status": "pass", "detail": "nothing was created"}
    try:
        leftovers = resources.remove_all()
    except Exception as error:  # noqa: BLE001 - a cleanup crash is a leftover, not a harness abort
        leftovers = [f"{type(error).__name__}: {error}"]
    detail = "; ".join(leftovers) if leftovers else "every created resource was removed"
    return {"id": "cleanup", "status": "fail" if leftovers else "pass", "detail": detail}


def result_document(origin: str | None, checks: list[dict[str, Any]], cleanup: dict[str, Any]) -> dict[str, Any]:
    failed = sum(check["status"] != "pass" for check in [*checks, cleanup])
    oracle = checks[0]["expectedCount"] if checks else None
    return {"schema": SCHEMA, "stackOrigin": origin, "oracle": oracle,
            "checks": {"total": len(checks) + 1, "failed": failed}, "readers": checks, "cleanup": cleanup}


def run_prefix() -> str:
    return "waf" + dt.datetime.now(dt.timezone.utc).strftime("%m%d%H%M") + secrets.token_hex(2)


def publish_fixture(resources: RoundResources, fixture: dict[str, Any]):
    imported = resources.import_geojson(LAYER_NAME, fixture)
    return resources.publish(imported, PublishRequest(resources.name("svc"), LAYER_NAME, "Point"))


def certify(stack: StackAccess, pins: dict[str, Any], fixture: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """The result document, and whether the readers ran at all."""
    origin, key = stack
    oracle = len(fixture["features"])
    resources, agent_key = None, ""
    with tempfile.TemporaryDirectory(prefix="clients-through-waf-") as work:
        try:
            resources = RoundResources(StackClient(origin, key, ADMIN_AGENT), run_prefix())
            layer = publish_fixture(resources, fixture)
            agent_key = resources.create_key("agent", READING_AGENT_GRANTS)[1]
        except Exception as error:  # noqa: BLE001 - any setup failure still writes an all-failed result
            checks, readers_ran = failed_readers(oracle, f"fixture setup failed: {type(error).__name__}: {error}"), False
        else:
            target = Target(origin, key, agent_key, str(layer.catalog_id), layer.service, pins, Path(work))
            checks, readers_ran = read_layer(target, oracle), True
        finally:
            cleanup = cleanup_check(resources)
    return redacted(result_document(origin, checks, cleanup), agent_key), readers_ran


def read_layer(target: Target, oracle: int) -> list[dict[str, Any]]:
    return [run_reader(entry, target, oracle) for entry in READERS]


def write_result(path: Path, document: dict[str, Any], key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(redacted(document, key), indent=2) + "\n")


def summarize(document: dict[str, Any]) -> None:
    for check in [*document["readers"], document["cleanup"]]:
        print(f"{check['status']:4} {check['id']}: {check.get('featureCount', '-')}/{document['oracle']} "
              f"403s={check.get('forbidden403', 0)}")
    print(f"{document['checks']['failed']} of {document['checks']['total']} checks failed")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, required=True, help="platform-manifest.yaml holding the client pins")
    parser.add_argument("--out", type=Path, required=True, help="where to write the result JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    key = os.environ.get(readers.KEY_ENV, "")
    fixture = json.loads(FIXTURE.read_text())
    oracle = len(fixture["features"])
    try:
        origin = stack_origin(os.environ.get(URL_ENV, ""))
        if not key:
            raise HarnessError(f"{readers.KEY_ENV} is not set")
        pins = load_pins(args.manifest)
    except HarnessError as error:
        document = result_document(None, failed_readers(oracle, str(error)), cleanup_check(None))
        write_result(args.out, document, key)
        print(error, file=sys.stderr)
        return 1
    document, readers_ran = certify(StackAccess(origin, key), pins, fixture)
    write_result(args.out, document, key)
    summarize(redacted(document, key))
    return 0 if readers_ran else 1


if __name__ == "__main__":
    sys.exit(main())
