"""The checks of the routes that read XML, and of the map route that must not, against a server that misbehaves."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
import random
import threading
import xml.etree.ElementTree as ElementTree

import pytest

from security_gate.checks_boundary import run_parser_bound_checks
from security_gate.client import CheckOutcome, TargetConfig
from security_gate.parser_fuzz import FuzzConfig, FuzzFailure, run_parser_fuzzing
from security_gate.parser_fuzz_payloads import build_xml_request
from security_gate.stand_in import MAP_CAPABILITIES, WFS_CAPABILITIES, FaultConfig, StandInServer
from security_gate.xml_routes import (
    FILTER_XML_REFUSAL,
    SOAP_PATH,
    first_map_layer,
    first_wfs_type_name,
    map_request,
    wfs_filter_request,
    with_filter_xml,
    with_style_document,
)

TIME_LIMIT_S = 0.3
MISREAD_XML = {
    "accepts": "HTTP 200", "fails": "HTTP 500", "stays silent": "TimeoutError", "refuses a parameter": "HTTP 400"}
XML_CONTROLS = ["control-wps-capabilities"]
READ_STYLE_DOCUMENTS = ["refuses", "fails", "draws"]


@pytest.fixture
def stand_in() -> Iterator[tuple[TargetConfig, FaultConfig]]:
    faults = FaultConfig()
    server = StandInServer(faults)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield TargetConfig(f"http://127.0.0.1:{server.server_address[1]}", sink_url="", admin_key="", timeout_s=TIME_LIMIT_S), faults
    finally:
        server.shutdown()
        server.server_close()


def outcome(target: TargetConfig, name: str) -> CheckOutcome:
    return next(item for item in run_parser_bound_checks(target) if item.name == name)


def soap_failures(target: TargetConfig) -> list[FuzzFailure]:
    config = FuzzConfig(seed=5, budget_s=20.0, per_case_timeout_s=TIME_LIMIT_S, max_cases_per_surface=2)
    return [item for item in run_parser_fuzzing(target, config).failures if item.path == SOAP_PATH]


def test_wps_and_soap_pass_when_their_xml_reader_refuses(stand_in):
    target, _ = stand_in
    assert outcome(target, "wps-nested-xml").passed
    assert soap_failures(target) == []


@pytest.mark.parametrize("reaction", MISREAD_XML)
def test_a_wps_route_that_does_not_refuse_nested_xml_as_xml_fails_the_gate(stand_in, reaction):
    target, faults = stand_in
    faults.xml_reader = reaction
    found = outcome(target, "wps-nested-xml")
    assert not found.passed and MISREAD_XML[reaction] in found.detail


@pytest.mark.parametrize("reaction", MISREAD_XML)
def test_a_soap_route_that_does_not_refuse_malformed_xml_as_xml_fails_the_fuzz(stand_in, reaction):
    target, faults = stand_in
    faults.xml_reader = reaction
    found = soap_failures(target)
    assert len(found) == 1 and MISREAD_XML[reaction] in found[0].reason


def test_a_wps_route_that_refuses_a_valid_request_too_fails_the_gate(stand_in):
    target, faults = stand_in
    assert all(outcome(target, name).passed for name in XML_CONTROLS)
    faults.xml_reader = "refuses everything"
    assert not any(outcome(target, name).passed for name in XML_CONTROLS)


def test_a_map_that_ignores_the_style_document_passes(stand_in):
    assert outcome(stand_in[0], "wms-ignores-style-document").passed


@pytest.mark.parametrize("reaction", READ_STYLE_DOCUMENTS)
def test_a_map_that_depends_on_the_style_document_fails_the_gate(stand_in, reaction):
    target, faults = stand_in
    faults.style_document = reaction
    assert not outcome(target, "wms-ignores-style-document").passed


def test_a_map_service_that_draws_nothing_fails_the_gate(stand_in):
    target, faults = stand_in
    faults.drawn_map = b"<ServiceExceptionReport/>"
    assert not outcome(target, "wms-ignores-style-document").passed


def test_a_map_service_that_does_not_answer_fails_the_gate(stand_in):
    target, faults = stand_in
    faults.missing_resources = True
    assert not outcome(target, "wms-ignores-style-document").passed


def test_the_soap_fuzz_sends_no_document_that_a_server_could_accept():
    for seed in range(200):
        request = build_xml_request(random.Random(seed), TargetConfig("", sink_url="", admin_key=""), 1)
        assert request.path == SOAP_PATH
        try:
            ElementTree.fromstring(request.body)
        except ElementTree.ParseError:
            continue
        assert b"<!DOCTYPE" in request.body


def test_the_map_request_names_the_listed_layer_and_all_required_parameters():
    layer = first_map_layer(MAP_CAPABILITIES.decode())
    target = replace(TargetConfig("", sink_url="", admin_key=""), service_name="maui zoning")
    request = map_request(target, layer)
    assert request.path == (
        "/ogc/services/maui%20zoning/wms?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=maui_zoning&STYLES=&CRS=CRS:84"
        "&BBOX=-156.710000,20.690000,-156.390000,20.910000&WIDTH=64&HEIGHT=64&FORMAT=image/png")
    assert with_style_document(request, layer).path.startswith(f"{request.path}&SLD_BODY=%3C%21DOCTYPE")
    with pytest.raises(ValueError, match="no layer"):
        first_map_layer("<WMS_Capabilities/>")


def test_wfs_and_wms_filter_xml_checks_pass_when_reader_refuses(stand_in):
    target, _ = stand_in
    assert outcome(target, "wfs-filter-invalid-xml").passed
    assert outcome(target, "wms-filter-invalid-xml").passed


@pytest.mark.parametrize("reaction", ["accepts", "fails", "early"])
def test_wfs_and_wms_filter_xml_checks_fail_on_wrong_stage_or_accept(stand_in, reaction):
    target, faults = stand_in
    faults.filter_xml_reaction = reaction
    wfs = outcome(target, "wfs-filter-invalid-xml")
    wms = outcome(target, "wms-filter-invalid-xml")
    assert not wfs.passed and FILTER_XML_REFUSAL in wfs.detail
    assert not wms.passed and FILTER_XML_REFUSAL in wms.detail


def test_wms_filter_xml_check_fails_when_http_200_refusal_leaks_error_details_or_secret(stand_in):
    target, faults = stand_in
    secret = "WmsFilterSecretToken456!"
    target_with_secret = replace(target, secrets=(secret,))
    faults.filter_xml_leak = f"Npgsql.PostgresException: bad filter\n   at Honua.Wms() in /app/src/Wms.cs ({secret})"
    expected_markers = ("npgsql-driver", "postgres-exception", "dotnet-stack-frame", "source-path-app-src", "echoed-secret")

    wms = outcome(target_with_secret, "wms-filter-invalid-xml")
    assert not wms.passed
    assert wms.status == 200
    assert "leaks=" in wms.detail
    assert all(marker in wms.detail for marker in expected_markers)
    assert secret not in wms.detail

    wfs = outcome(target_with_secret, "wfs-filter-invalid-xml")
    assert not wfs.passed
    assert wfs.status == 400
    assert all(marker in wfs.detail for marker in expected_markers)


def test_wfs_filter_helpers_encode_type_name_and_filter():
    type_name = first_wfs_type_name(WFS_CAPABILITIES.decode())
    assert type_name == "maui_zoning"
    request = wfs_filter_request(type_name)
    assert request.path.startswith("/wfs?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES=maui_zoning&FILTER=%3C%21DOCTYPE")
    layer = first_map_layer(MAP_CAPABILITIES.decode())
    wms = with_filter_xml(map_request(TargetConfig("", sink_url="", admin_key=""), layer))
    assert "&FILTER=%3C%21DOCTYPE" in wms.path
    with pytest.raises(ValueError, match="no WFS|no feature type"):
        first_wfs_type_name("<WFS_Capabilities/>")
