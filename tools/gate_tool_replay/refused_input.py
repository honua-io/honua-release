"""The security gate's malformed requests, and its controls on a layer that is there and on one that is not."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
import random
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

from live_failure_suite.probe_layer import ProbeLayer
from live_failure_suite.service_api import ServiceApi
from live_failure_suite.waiting import Clock, Deadline
from security_gate import checks_boundary, parser_fuzz
from security_gate.client import HttpResult, RequestSpec, TargetConfig, resolve_featureserver_layer, send_http
from security_gate.parser_fuzz_payloads import SURFACE_REQUEST_BUILDERS

from .refusals import drop

LAYER_LIMIT_SECONDS = 300.0
UNKNOWN_LAYER = "999999"
# An import takes this name for its table too, so it holds no hyphen.
SERVICE = "maui_zoning"
SERVICES_PATH = "/api/v1/admin/services"
XML_SURFACE = "xml-wfs-soap"
SOAP_CASE = 1
UNRECORDED_PROBES = {"cql2-invalid-syntax", "featureserver-invalid-where"}


@dataclass(frozen=True)
class GateTarget:
    """The layer the gate asks about, and what sends its requests."""

    config: TargetConfig
    send: Callable[..., HttpResult]


def read_refusals(target: GateTarget) -> dict[str, Any]:
    missing = replace(target.config, layer_id=UNKNOWN_LAYER, featureserver_layer=UNKNOWN_LAYER)
    probes = [probe for probe in checks_boundary._parser_probes(target.config) if probe.name not in UNRECORDED_PROBES]
    with (patch.object(checks_boundary, "send_http", target.send),
          patch.object(checks_boundary, "_parser_probes", lambda _: probes),
          patch.object(checks_boundary, "_xml_filter_checks", lambda *_: [])):
        outcomes = checks_boundary.run_parser_bound_checks(target.config)
        controls = [checks_boundary._evaluate_baseline_control(missing, probe)
                    for probe in checks_boundary._parser_baseline_controls(missing)]
    return {**{item.name: [item.passed, item.status] for item in outcomes},
            "fuzzed-soap": _soap_fuzz_failure(target),
            **{f"{item.name}-without-the-layer": [item.passed, item.status] for item in controls}}


def _soap_fuzz_failure(target: GateTarget) -> str:
    """Why the parser fuzz objects to the answer to its first SOAP document; empty when it does not."""
    request = SURFACE_REQUEST_BUILDERS[XML_SURFACE](random.Random(XML_SURFACE), target.config, SOAP_CASE)
    case = parser_fuzz.FuzzCase(XML_SURFACE, SOAP_CASE, request)
    with patch.object(parser_fuzz, "send_http", target.send):
        failure = parser_fuzz._evaluate_case(target.config, case, parser_fuzz.FuzzConfig(seed=0))[1]
    return failure.reason if failure else ""


@contextmanager
def public_layer(api: ServiceApi, clock: Clock, cafile: str) -> Iterator[GateTarget]:
    """An editable layer that anyone may read and write, as the gate's seeded one; removed again afterwards."""
    def send(base_url: str, spec: RequestSpec, timeout: float = LAYER_LIMIT_SECONDS) -> HttpResult:
        return send_http(base_url, replace(spec, cafile=cafile), timeout)

    config = TargetConfig(base_url=api.origin, sink_url="", admin_key="", service_name=SERVICE)
    layer = ProbeLayer(api, SERVICE)
    layer.create(Deadline.after(clock, LAYER_LIMIT_SECONDS))
    config = replace(config, layer_id=layer._collection, write_layer_id=layer._collection)
    policy = {"allowAnonymous": True, "allowAnonymousWrite": True}
    service = f"{SERVICES_PATH}/{quote(SERVICE)}"
    api.request("PUT", f"{service}/access-policy", json=policy)
    with patch("security_gate.client.send_http", send):
        config = resolve_featureserver_layer(config)
    api.request("PUT", f"{service}/layers/{config.featureserver_layer}/metadata", json={"accessPolicy": policy})
    try:
        yield GateTarget(config, send)
    finally:
        drop(layer.remove)
