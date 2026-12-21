"""Controlled offline composition evidence only; never a canonical producer."""
from __future__ import annotations

import json
import base64
import hashlib
import copy
from pathlib import Path
import subprocess
import sys
import unittest

import mcp_map_package_validation as validation
from mcp_render_validation_controls import FIXTURE, bootstrap, runtime
from mcp_result_frame import FIXED_NOTICE
from mcp_result_frame_variants import frame_variants

HERE = Path(__file__).resolve().parent
CREDENTIAL = "controlled-private-key"
CONTROL_SALT = bytes.fromhex("a" * 32)
CONTROL_FINGERPRINT = "scrypt:" + CONTROL_SALT.hex() + ":" + hashlib.scrypt(
    CREDENTIAL.encode(), salt=CONTROL_SALT, n=16384, r=8, p=1, dklen=32).hex()


def encoded_body(value):
    body = json.dumps(value).encode()
    return {"bodyBase64": base64.b64encode(body).decode(), "bodySha256": "sha256:" + hashlib.sha256(body).hexdigest()}


def bind_launch(client, wire, selector="sdk"):
    """Explicit synthetic launch records for pure-judge negatives only.

    These fixtures never supply actual-client execution credit.
    """
    manifest_bytes = (HERE / "mcp_fixed_client_manifest.v1.json").read_bytes()
    selected = json.loads(manifest_bytes)["clients"][selector]
    files = selected["files"]
    digest = lambda data: "sha256:" + hashlib.sha256(data).hexdigest()
    client.update(exitCode=client.get("exitCode", 0), exitSignal=None, timedOut=False)
    if selector == "sdk":
        client["stdout"] = json.dumps({"processId": client["processId"], "sessionSha256": client["sessionSha256"], "output": client["output"]})
        client["stderr"] = ""
    wire["clientProcessId"] = client["processId"]
    initial = wire["initialize"]["request"]
    initial["params"]["clientInfo"] = selected["clientInfo"]
    initial.update(encoded_body({key: initial[key] for key in ("jsonrpc", "id", "method", "params")}))
    client["launch"] = {"schema": "honua.mcp-fixed-client-launch/v1", "selector": selector,
        "package": {"name": selected["name"], "version": selected["version"], "integrity": selected["integrity"], "fileCount": len(files),
            "filesSha256": digest(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()),
            "packageJsonSha256": "sha256:"+files["package.json"], "entry": selected["entry"], "entrySha256": "sha256:"+files[selected["entry"]]},
        "manifestSha256": digest(manifest_bytes), "launcherSha256": digest((HERE/"mcp_fixed_client_launcher.mjs").read_bytes()),
        "sdkRunnerSha256": digest((HERE/"mcp_fixed_sdk_runner.mjs").read_bytes()),
        "request": {"endpoint": wire["listener"], "method": wire["method"], "params": wire["expectedParams"], "authenticated": wire["authenticated"]},
        **{key: client[key] for key in ("processId", "exitCode", "exitSignal", "timedOut")},
        "stdoutSha256": digest(client["stdout"].encode()), "stderrSha256": digest(client["stderr"].encode())}
    return client


def control_wire(method, params, result, position, authenticated):
    fingerprint = CONTROL_FINGERPRINT
    session = "sha256:" + hashlib.sha256(f"controlled-session-{position}".encode()).hexdigest()
    def request(identifier, selected, arguments, fresh):
        frame = {"jsonrpc": "2.0", "id": identifier, "method": selected, "params": arguments}
        return {**frame, **encoded_body(frame), "sessionSha256": None if fresh else session,
                "credentialPresent": authenticated, "credentialFingerprint": fingerprint if authenticated else None,
                "authorizationPresent": False, "cookiePresent": False}
    def response(frame, initialize=False):
        return {"status": 200, "contentType": "application/json", "contentEncoding": "", "sessionSha256": session if initialize else None,
                "complete": True, "delivered": True, **encoded_body(frame)}
    frame = {"jsonrpc": "2.0", "id": 1}
    # Preserve even forbidden outer data in a controlled refusal: the semantic
    # judge must reject it, rather than the fixture silently deleting the leak.
    frame.update(copy.deepcopy(result) if isinstance(result, dict) and "error" in result else {"result": result})
    wire = {"schema": "honua.mcp-candidate-wire/v1", "upstream": "http://127.0.0.1:8080/mcp", "listener": "http://127.0.0.1:43123/mcp",
            "method": method, "expectedParams": params, "authenticated": authenticated, "expectedCredentialFingerprint": fingerprint,
            "invalid": False, "completed": True,
            "initialize": {"request": request(0, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "controlled-installed-sdk", "version": "1.32.1"}}, True),
                "response": response({"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "2025-06-18", "capabilities": {},
                    "serverInfo": {"name": "controlled", "version": "0.0.0"}}}, True)},
            "invocation": {"request": request(1, method, params, False), "response": response(frame)}}
    public = {"error": copy.deepcopy(frame["error"])} if "error" in frame else copy.deepcopy(frame["result"])
    client = {"kind": "sdk", "canonicalClient": "Official MCP TypeScript SDK", "version": "1.32.1", "processId": 123,
              "requestUrl": wire["listener"], "sessionSha256": session, "output": public}
    bind_launch(client, wire)
    return wire, client, frame if "error" in frame else frame["result"]


def bind_controls(value):
    """Make changed controlled server output agree with wire/client, so the
    authored semantic oracle—not an earlier copied-response check—rejects it."""
    value["canonicalClient"], value["clientVersion"] = "Official MCP TypeScript SDK", "1.32.1"
    for position, case in enumerate(value["cases"]):
        case["wire"], case["client"], case["result"] = control_wire("tools/call", {"name": "honua_create_map", "arguments": case["arguments"]}, case["result"], position, case["authenticated"])
    for position, read in enumerate(value["reads"], 4):
        read["wire"], read["client"], read["result"] = control_wire("resources/read", {"uri": read["uri"]}, read["result"], position, read["authenticated"])
    return value


def responses():
    # Explicit independent expected composition, not output from the oracle or
    # a server. In particular bindingId must become sourceId and integer EPSG
    # must become the canonical CRS spelling without losing the authored view.
    package = {"mapId": "map_controlled", "format": "honua_map.v1", "status": "Draft",
               "templateId": "sdkreg-authored-template", "themeId": "theme_sdkreg_authored",
               "styleRefs": [{"styleId": "style_sdkreg_authored"}],
               "sourceBindings": [{"sourceId": "authored-area", "protocol": "geoservices_feature_service",
                   "locator": {"url": "http://localhost:8080/rest/services/allocated-service-id/FeatureServer",
                               "serviceId": "allocated-service-id", "layerId": "3"},
                   "filter": "name = 'block'", "metadata": {"sdkregPurpose": "authored-composition"}}],
               "initialView": {"bbox": [-90, 0, -45, 60], "crs": "EPSG:4326"},
               "createdAt": "2026-10-19T00:00:00Z"}
    value = {"status": "created", "mapId": "map_controlled", "resourceUri": "honua://maps/map_controlled",
             "warnings": [], "map": package}
    def error():
        item = {"status": "error", "code": "invalid_argument", "message": "Controlled authored invalid selector"}
        return {"isError": True, "structuredContent": item, "content": [{"type": "text", "text": json.dumps(item)}]}
    denied = {"status": "error", "code": "unauthenticated", "message": "Controlled unauthenticated creation",
              "requiresReauthentication": True, "error": {"kind": "AuthorizationDenied", "message": "Controlled unauthenticated creation"}}
    return [{"isError": False, "structuredContent": value, "content": [{"type": "text", "text": json.dumps(value)}]}, error(), error(),
            {"isError": True, "structuredContent": denied, "content": [{"type": "text", "text": json.dumps(denied)}]}]


def reads():
    uri = "honua://maps/map_controlled"
    value = {"kind": "map", "mapId": "map_controlled", "resourceUri": uri,
             "status": "draft", "deploymentCount": 0, "deploymentResourceUris": [], "provenance": {}}
    return [{"contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(value)}]},
            {"error": {"code": -32002, "message": "Controlled unknown package", "data": {"code": "not_found"}}},
            {"error": {"code": -32000, "message": "Controlled unauthenticated read", "data": {
                "code": "unauthenticated", "requiresReauthentication": True}}}]


def observations():
    value = validation.scenario(FIXTURE, bootstrap())
    value["runtimeBefore"], value["runtimeAfter"] = runtime(), runtime()
    for case, result in zip(value["cases"], responses(), strict=True):
        case["result"] = result
    uri = "honua://maps/map_controlled"
    value["reads"] = [{"id": name, "uri": selected, "authenticated": authenticated, "result": result}
                      for (name, selected, authenticated), result in zip([
                          ("fresh-created", uri, True), ("unknown-package", uri + "-uncreated", True),
                          ("anonymous-created", uri, False)], reads(), strict=True)]
    return bind_controls(value)


def sync_text(value):
    result = value["cases"][0]["result"]
    result["content"][0]["text"] = json.dumps(result["structuredContent"])


class MapPackageControls(unittest.TestCase):
    def test_large_structured_result_accepts_only_the_servers_exact_size_summary(self):
        # honua-server elides the text block of a structured result of 1024+ characters to this
        # line (McpToolHelpers.DefaultLargePayloadSummary); the payload stays in structuredContent.
        value = {"results": [{"address": "380 New York St, Redlands, CA 92373 " + str(n), "score": 100} for n in range(20)]}
        size = len(json.dumps(value, separators=(",", ":")))
        summary = f"Structured result ({size:,} chars) returned in structuredContent; text summary elided to conserve context."
        result = {"isError": False, "structuredContent": value, "content": [{"type": "text", "text": summary}]}
        self.assertEqual(validation.json_tool_output(result), value)
        for text in (summary.replace(f"{size:,}", f"{size + 7:,}"), summary.replace("elided", "omitted"),
                     f"Structured result ({size} chars) returned in structuredContent; text summary elided to conserve context."
                     if size >= 1000 else summary + " "):
            changed = {**result, "content": [{"type": "text", "text": text}]}
            with self.subTest(text=text[:40]), self.assertRaises(ValueError):
                validation.json_tool_output(changed)
        small = {"isError": False, "structuredContent": {"a": 1},
                 "content": [{"type": "text", "text": "Structured result (1,050 chars) returned in structuredContent; text summary elided to conserve context."}]}
        with self.assertRaises(ValueError): validation.json_tool_output(small)
        no_structured = {"isError": False, "content": [{"type": "text", "text": summary}]}
        with self.assertRaises(ValueError): validation.json_tool_output(no_structured)

    def test_framed_fixed_notice_and_half_framed_server_results(self):
        for label, value, refused in frame_variants(observations, lambda value: value["cases"] + value["reads"], bind_controls):
            with self.subTest(server=label):
                if refused:
                    with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), value)
                else:
                    self.assertTrue(validation.judge(FIXTURE, bootstrap(), value)["freshReadback"])

    def test_untrusted_structured_output_requires_its_notice(self):
        value = {"dataTrust": "untrusted_external_data", "status": "created"}
        serialized = json.dumps(value, separators=(",", ":"))
        for content in ([{"type": "text", "text": serialized}, {"type": "text", "text": FIXED_NOTICE}],
                        [{"type": "text", "text": "Untrusted data follows."}, {"type": "text", "text": serialized}],
                        [{"type": "text", "text": serialized}]):
            result = {"isError": False, "structuredContent": value, "content": content}
            with self.subTest(content=content[0]["text"][:30]), self.assertRaises(ValueError):
                validation.structured_text_content(result)
        trusted = {"isError": False, "structuredContent": {"status": "created"},
                   "content": [{"type": "text", "text": FIXED_NOTICE}, {"type": "text", "text": '{"status":"created"}'}]}
        with self.assertRaises(ValueError): validation.json_tool_output(trusted)

    def test_refusals_accept_only_a_plain_next_action_sentence(self):
        self.assertTrue(validation.valid_next_action({"code": "not_found"}))
        self.assertTrue(validation.valid_next_action({"nextAction": "Sign in, then retry."}))
        for bad in ("", "  ", 7, None, ["Sign in"], "x" * 1025):
            with self.subTest(bad=str(bad)[:10]): self.assertFalse(validation.valid_next_action({"nextAction": bad}))
        refusal = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32002, "message": "Map is not a known draft.",
                   "data": {"code": "not_found", "nextAction": "Check the id with the matching list tool."}}}
        validation.resource_refusal(refusal, -32002, "not_found")
        refusal["error"]["data"]["nextAction"] = ""
        with self.assertRaises(ValueError): validation.resource_refusal(refusal, -32002, "not_found")

    def test_json_numeric_round_trip_preserves_value_but_never_boolean_identity(self):
        self.assertTrue(validation.same_json({"bbox": [-90.0, 0.0, -45.0, 60.0]}, {"bbox": [-90, 0, -45, 60]}))
        self.assertFalse(validation.same_json({"bbox": [-90, False, -45, 60]}, {"bbox": [-90.0, 0.0, -45.0, 60.0]}))
        self.assertFalse(validation.same_json(1, True))
        self.assertFalse(validation.same_json(float("nan"), float("nan")))
        value = observations()
        # This is the real JSON number normalization performed by JS, not a
        # copied expected scenario; unchanged wire/client outputs stay bound.
        value["cases"][0]["arguments"]["initialView"]["bbox"] = [-90, 0, -45, 60]
        self.assertTrue(validation.judge(FIXTURE, bootstrap(), value)["freshReadback"])

    def test_authored_composition_and_actual_resource_contract(self):
        judged = validation.judge(FIXTURE, bootstrap(), observations())
        self.assertTrue(all(judged[key] for key in ("positive", "negative", "mediaSchema", "freshReadback", "scratchOnly")))
        authored = validation.scenario(FIXTURE, bootstrap())["cases"][0]["arguments"]
        self.assertEqual({"bbox": [-90, 0, -45, 60], "crs": 4326}, authored["initialView"])
        self.assertEqual("allocated-service-id", authored["sourceBindings"][0]["serviceId"])
        self.assertEqual("3", authored["sourceBindings"][0]["layerId"])

    def test_ignored_or_changed_geometry_and_selectors_refuse(self):
        for name in ("bbox", "boolean-coordinate", "crs", "binding-id", "protocol", "locator", "filter", "metadata", "style", "theme", "template", "status"):
            with self.subTest(name=name):
                value = observations(); package = value["cases"][0]["result"]["structuredContent"]["map"]
                if name == "bbox": package["initialView"]["bbox"] = [0, 0, 1, 1]
                elif name == "boolean-coordinate": package["initialView"]["bbox"][1] = False
                elif name == "crs": package["initialView"]["crs"] = "EPSG:3857"
                elif name == "binding-id": package["sourceBindings"][0]["sourceId"] = "ignored"
                elif name == "protocol": package["sourceBindings"][0]["protocol"] = "wms"
                elif name == "locator": package["sourceBindings"][0]["locator"]["layerId"] = "17"
                elif name in ("filter", "metadata"): package["sourceBindings"][0].pop(name)
                elif name == "style": package["styleRefs"] = []
                elif name == "theme": package["themeId"] = "ignored"
                elif name == "template": package["templateId"] = "ignored"
                else: package["status"] = "Ready"
                sync_text(value)
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), bind_controls(value))

    def test_missing_conflicting_or_unrelated_success_media_refuses(self):
        for name in ("missing", "conflict", "image", "array", "not-json"):
            with self.subTest(name=name):
                value = observations(); result = value["cases"][0]["result"]
                if name == "missing": result.clear()
                elif name == "conflict": result["content"][0]["text"] = "{}"
                elif name == "image": result["content"].append({"type": "image", "data": "AA==", "mimeType": "image/png"})
                elif name == "array": result["structuredContent"] = []
                else: result["content"][0]["text"] = "not JSON"
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), bind_controls(value))

    def test_new_uri_must_resolve_the_same_draft_with_no_deployment_credit(self):
        for name in ("missing", "id", "uri", "mime", "status", "count", "boolean-count", "edges", "kind"):
            with self.subTest(name=name):
                value = observations(); item = value["reads"][0]["result"]["contents"][0]; payload = json.loads(item["text"])
                if name == "missing": value["reads"] = []
                elif name == "uri": item["uri"] += "-other"
                elif name == "mime": item["mimeType"] = "text/plain"
                elif name == "id": payload["mapId"] = "map_other"
                elif name == "status": payload["status"] = "published"
                elif name == "count": payload["deploymentCount"] = 1
                elif name == "boolean-count": payload["deploymentCount"] = False
                elif name == "edges": payload["deploymentResourceUris"] = ["honua://deployments/imaginary"]
                else: payload["kind"] = "app"
                item["text"] = json.dumps(payload)
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), bind_controls(value))

    def test_resource_refusals_require_server_codes_and_no_data(self):
        for index in (1, 2):
            for name in ("accepted", "code", "semantic", "missing-message", "leak", "nested-leak", "reauth"):
                if index == 1 and name == "reauth": continue
                with self.subTest(index=index, name=name):
                    value = observations(); result = value["reads"][index]["result"]
                    if name == "accepted": result.clear(); result["contents"] = []
                    elif name == "code": result["error"]["code"] = -32603
                    elif name == "semantic": result["error"]["data"]["code"] = "internal"
                    elif name == "missing-message": result["error"]["message"] = ""
                    elif name == "leak": result["contents"] = [{"text": "secret"}]
                    elif name == "nested-leak": result["error"]["data"]["record"] = {"secret": "row"}
                    else: result["error"]["data"]["requiresReauthentication"] = False
                    with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), bind_controls(value))

    def test_bad_identity_timestamp_or_success_envelope_refuses(self):
        for name in ("id", "uri", "created", "naive", "warnings", "failed"):
            with self.subTest(name=name):
                value = observations(); output = value["cases"][0]["result"]["structuredContent"]
                if name == "id": output["map"]["mapId"] = "map_other"
                elif name == "uri": output["resourceUri"] = "https://unowned.example/maps/map_controlled"
                elif name == "created": output["map"]["createdAt"] = "tomorrow"
                elif name == "naive": output["map"]["createdAt"] = "2026-10-19T00:00:00"
                elif name == "warnings": output["warnings"] = [{"code": "sourceNotResolved", "path": "source", "message": "unresolved"}]
                else: value["cases"][0]["result"]["isError"] = True
                sync_text(value)
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), bind_controls(value))

    def test_resource_error_identifier_cannot_hide_arbitrary_data(self):
        valid = reads()[1]
        validation.resource_refusal(valid, -32002, "not_found")
        for identifier in ({"record": {"secret": "row"}}, ["secret"], True, "", 9007199254740992):
            with self.subTest(identifier=identifier):
                value = copy.deepcopy(valid); value["id"] = identifier
                with self.assertRaises(ValueError): validation.resource_refusal(value, -32002, "not_found")

    def test_anonymous_creation_requires_refusal_no_forwarded_authority_or_creator_session(self):
        for name in ("accepted", "wrong-code", "forwarded-auth", "creator-session", "missing-wire", "local-error"):
            with self.subTest(name=name):
                value = observations(); case = value["cases"][3]
                if name == "accepted":
                    case["result"] = responses()[0]; bind_controls(value)
                elif name == "wrong-code":
                    case["result"]["structuredContent"]["code"] = "not_found"
                    case["result"]["content"][0]["text"] = json.dumps(case["result"]["structuredContent"]); bind_controls(value)
                elif name == "forwarded-auth":
                    for record in (case["wire"]["initialize"], case["wire"]["invocation"]):
                        record["request"]["credentialPresent"] = True
                        record["request"]["credentialFingerprint"] = CONTROL_FINGERPRINT
                elif name == "creator-session":
                    creator = value["cases"][0]["wire"]["initialize"]["response"]["sessionSha256"]
                    case["wire"]["initialize"]["response"]["sessionSha256"] = creator
                    case["wire"]["invocation"]["request"]["sessionSha256"] = creator
                    case["client"]["sessionSha256"] = creator
                elif name == "missing-wire": case["wire"] = None
                else: case["client"]["output"] = {"error": {"message": "local catalog refusal"}}
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), value)

    def test_anonymous_tool_denial_refuses_success_unrelated_error_and_creation_fields_or_data(self):
        for name in ("success-flag", "wrong-code", "missing-reauth", "false-reauth", "creation-id", "creation-body", "nested-effect", "unrelated-error", "missing-structured", "missing-text", "empty-text", "rpc-refusal"):
            with self.subTest(name=name):
                value = observations(); result = value["cases"][3]["result"]; output = result["structuredContent"]
                if name == "success-flag": result["isError"] = False
                elif name == "wrong-code": output["code"] = "not_found"
                elif name == "missing-reauth": output.pop("requiresReauthentication")
                elif name == "false-reauth": output["requiresReauthentication"] = False
                elif name == "creation-id": output["mapId"] = "map_unexpected"
                elif name == "creation-body": output["map"] = {"mapId": "map_unexpected"}
                elif name == "nested-effect": output["error"]["resourceUri"] = "honua://maps/map_unexpected"
                elif name == "unrelated-error": output["error"]["kind"] = "UnknownDataset"
                elif name == "missing-structured": result.pop("structuredContent")
                elif name == "missing-text": result.pop("content")
                elif name == "empty-text": result["content"] = []
                else: value["cases"][3]["result"] = {"error": {"code": -32000, "message": "Controlled unauthenticated creation",
                    "data": {"code": "unauthenticated", "requiresReauthentication": True}}}
                if name not in ("rpc-refusal", "missing-text", "empty-text"): result["content"][0]["text"] = json.dumps(output)
                bind_controls(value)
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), value)

    def test_wire_response_id_must_match_the_actual_request_even_when_scalar(self):
        for identifier in ({"secret": "row"}, ["secret"], True, 2, "1", None):
            with self.subTest(identifier=identifier):
                value = observations(); record = value["reads"][1]["wire"]["invocation"]["response"]
                frame = json.loads(base64.b64decode(record["bodyBase64"])); frame["id"] = identifier
                record.update(encoded_body(frame)); value["reads"][1]["result"] = frame
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), value)

    def test_missing_wrong_uri_session_authority_candidate_or_response_observation_refuses(self):
        for name in ("missing", "uri", "method", "session", "reused", "credential", "anonymous-inherited", "authorization", "candidate", "response", "missing-delivery", "raw-header"):
            with self.subTest(name=name):
                value = observations(); wire = value["reads"][0]["wire"]
                if name == "missing": value["reads"][0]["wire"] = None
                elif name == "uri": wire["expectedParams"]["uri"] += "-other"
                elif name == "method": wire["method"] = "tools/list"
                elif name == "session": wire["invocation"]["request"]["sessionSha256"] = "sha256:" + "0" * 64
                elif name == "reused":
                    previous = value["cases"][0]["wire"]["initialize"]["response"]["sessionSha256"]
                    wire["initialize"]["response"]["sessionSha256"] = wire["invocation"]["request"]["sessionSha256"] = previous
                    value["reads"][0]["client"]["sessionSha256"] = previous
                elif name == "credential": wire["invocation"]["request"]["credentialFingerprint"] = "sha256:" + "0" * 64
                elif name == "anonymous-inherited": value["reads"][2]["wire"]["initialize"]["request"]["credentialPresent"] = True
                elif name == "authorization": wire["invocation"]["request"]["authorizationPresent"] = True
                elif name == "candidate": wire["upstream"] = "http://127.0.0.1:8081/mcp"
                elif name == "response": wire["invocation"]["response"]["bodyBase64"] = base64.b64encode(b"{}").decode()
                elif name == "missing-delivery": wire["invocation"]["response"]["delivered"] = False
                else: wire["invocation"]["request"]["Authorization"] = "secret"
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), value)

    def test_inspector_lossy_diagnostics_are_distinct_from_original_server_error(self):
        value = observations(); value["canonicalClient"], value["clientVersion"] = "MCP Inspector", "2.10.1"
        for item in value["cases"] + value["reads"]:
            _, frame = validation.wire_frame(item["wire"]["invocation"])
            error = frame.get("error")
            item["client"] = {"kind": "inspector-cli", "canonicalClient": "MCP Inspector", "version": "2.10.1", "processId": 456,
                "requestUrl": item["wire"]["listener"], "exitCode": 1 if error else 5 if frame["result"].get("isError") else 0,
                "exitSignal": None, "timedOut": False, "stdout": "" if error else json.dumps({"result": frame["result"]}),
                "stderr": json.dumps({"error": {"code": "error", "message": error["message"]}}) if error else ""}
            bind_launch(item["client"], item["wire"], "inspector")
        self.assertTrue(validation.judge(FIXTURE, bootstrap(), value)["freshReadback"])
        changed = copy.deepcopy(value); changed["reads"][1]["client"]["stderr"] = json.dumps({"error": {"code": "error", "message": "unrelated local failure"}})
        with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), changed)
        changed = copy.deepcopy(value); changed["reads"][1]["wire"] = None
        with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), changed)
        # Keep source/package/request/output bindings valid so the actual
        # exit/diagnostic semantic check must refuse NO_APP and false success.
        for exit_code, code in [(2, "no_app"), (0, "error"), (1, "auth_required")]:
            with self.subTest(exit_code=exit_code, code=code):
                changed = copy.deepcopy(value); item = changed["reads"][1]
                _, frame = validation.wire_frame(item["wire"]["invocation"])
                item["client"]["exitCode"] = exit_code
                item["client"]["stderr"] = json.dumps({"error": {"code": code, "message": frame["error"]["message"]}})
                bind_launch(item["client"], item["wire"], "inspector")
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), changed)

    def test_launch_package_process_output_and_request_identity_cannot_be_self_reported(self):
        for field in ("missing", "manifest", "package", "launcher", "runner", "pid", "wire-pid", "endpoint", "request", "exit", "stdout", "client-info"):
            with self.subTest(field=field):
                value = observations(); item = value["cases"][0]; client = item["client"]; launch = client["launch"]
                if field == "missing": client.pop("launch")
                elif field == "manifest": launch["manifestSha256"] = "sha256:" + "f" * 64
                elif field == "package": launch["package"]["entrySha256"] = "sha256:" + "f" * 64
                elif field == "launcher": launch["launcherSha256"] = "sha256:" + "f" * 64
                elif field == "runner": launch["sdkRunnerSha256"] = "sha256:" + "f" * 64
                elif field == "pid": launch["processId"] += 1
                elif field == "wire-pid": item["wire"]["clientProcessId"] += 1
                elif field == "endpoint": launch["request"]["endpoint"] = "http://127.0.0.1:12345/mcp"
                elif field == "request": launch["request"]["method"] = "resources/read"
                elif field == "exit": client["exitCode"] = launch["exitCode"] = 1
                elif field == "stdout": client["stdout"] = "{}"
                else:
                    initial = item["wire"]["initialize"]["request"]
                    initial["params"]["clientInfo"] = {"name": "controlled-installed-client", "version": "1.32.1"}
                    initial.update(encoded_body({key: initial[key] for key in ("jsonrpc", "id", "method", "params")}))
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), value)

    def test_missing_raw_changed_request_bootstrap_or_runtime_refuses(self):
        for name in ("missing", "request", "source", "fixture", "bootstrap", "runtime-before", "runtime-after", "anonymous-auth"):
            with self.subTest(name=name):
                value, bound = observations(), bootstrap()
                if name == "missing": value["cases"].pop()
                elif name == "request": value["cases"][1]["arguments"]["initialView"]["bbox"] = [0, 0, 1, 1]
                elif name == "source": value["candidateSourceSha"] = "f" * 40
                elif name == "fixture": value["fixtureSha256"] = "sha256:" + "0" * 64
                elif name == "bootstrap": bound["ownedArea"]["layerId"] = 4
                elif name in ("runtime-before", "runtime-after"): value["runtimeBefore" if name == "runtime-before" else "runtimeAfter"]["startedAt"] = "different"
                else: value["reads"][2]["authenticated"] = True
                with self.assertRaises(ValueError): validation.judge(FIXTURE, bound, value)

    def test_both_invalid_authored_calls_require_typed_refusal(self):
        for index in (1, 2):
            for name in ("accepted", "wrong-code", "conflicting-text"):
                with self.subTest(index=index, name=name):
                    value = observations(); result = value["cases"][index]["result"]
                    if name == "accepted": result["isError"] = False
                    elif name == "wrong-code": result["structuredContent"]["code"] = "internal"
                    else: result["content"][0]["text"] = "{}"
                    with self.assertRaises(ValueError): validation.judge(FIXTURE, bootstrap(), bind_controls(value))


class StructuredTextContentControls(unittest.TestCase):
    """honua-server #6901 McpToolHelpers.BuildStructuredSuccess: [json], or [summary, json] at 1024+ chars."""

    @staticmethod
    def result(value, summary=None):
        text = json.dumps(value, separators=(",", ":"))
        lead = [{"type": "text", "text": summary}] if summary and len(text) >= 1024 else []
        return {"isError": False, "structuredContent": value, "content": lead + [{"type": "text", "text": text}]}

    def test_exact_server_shapes_pass(self):
        small, large = {"id": 1}, {"items": ["x" * 40 for _ in range(40)]}
        self.assertEqual(validation.structured_text_content(self.result(small)), small)
        self.assertEqual(validation.structured_text_content(self.result(large)), large)  # tool without a summarizer
        self.assertEqual(validation.structured_text_content(self.result(large, "Page returned."), summary="Page returned."), large)
        self.assertEqual(validation.structured_text_content(self.result(large, "Page returned.")), large)
        self.assertEqual(validation.structured_text_content(self.result(small), summary=False), small)

    def test_every_other_shape_is_refused(self):
        small, large = {"id": 1}, {"items": ["x" * 40 for _ in range(40)]}
        summary = {"type": "text", "text": "Page returned."}
        cases = {
            "summary-only": (self.result(large) | {"content": [summary]}, {}),
            "empty": (self.result(small) | {"content": []}, {}),
            "three-items": (self.result(large) | {"content": [summary, *self.result(large)["content"], *self.result(large)["content"]]}, {}),
            "json-mismatch": (self.result(small) | {"content": [{"type": "text", "text": json.dumps({"id": 2})}]}, {}),
            "json-not-last": (self.result(large) | {"content": [*self.result(large)["content"], summary]}, {}),
            "summary-below-threshold": (self.result(small) | {"content": [summary, *self.result(small)["content"]]}, {}),
            "pinned-summary-differs": (self.result(large, "Other summary."), {"summary": "Page returned."}),
            "pinned-summary-missing": (self.result(large), {"summary": "Page returned."}),
            "error-summarized": (self.result(large, "Page returned."), {"summary": False}),
            "non-text": (self.result(small) | {"content": [{"type": "image", "data": "AA==", "mimeType": "image/png"}]}, {}),
            "extra-member": (self.result(small) | {"content": [{"type": "text", "text": "{\"id\":1}", "annotations": {}}]}, {}),
            "duplicate-json-key": (self.result(small) | {"content": [{"type": "text", "text": '{"id":1,"id":1}'}]}, {}),
            "no-structured": ({"isError": False, "content": self.result(small)["content"]}, {}),
        }
        for name, (result, options) in cases.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                validation.structured_text_content(result, **options)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write-controls":
        directory = Path(sys.argv[2])
        subprocess.run([sys.executable, str(HERE / "mcp_render_validation_controls.py"), "--write-controls", str(directory)], check=True)
        (directory / "responses.json").write_text(json.dumps(responses()))
        (directory / "reads.json").write_text(json.dumps(reads()))
    else:
        unittest.main()
