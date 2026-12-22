"""Canonical (slim) parity checks — the target-agnostic behaviour every deploy target must exhibit
identically.

Per docs/TEST-STRATEGY.md: the full SDK x scenario matrix runs on ONE reference target (local docker);
deploy-target *parity* runs this small, data-independent, HTTP-level set on EVERY target and asserts
identical results. So these checks deliberately avoid SDK toolchains, Prometheus scrapes, or seeded
data — they probe the wire surface honua-server exposes anywhere it runs:

  health            GET /healthz                              -> 200
  geoservices-error a deliberately invalid GeoServices query  -> HTTP 200 + {"error":{...}} envelope
                    (the GeoServices REST convention; the same behaviour the SDK guard depends on, checked here at
                     the HTTP layer so it is target-agnostic)
  service-catalog   GET /rest/services?f=json                 -> 200 + JSON object (a catalog shape)
  capabilities      GET /api/v1/admin/capabilities?f=json      -> 200 + JSON (the control-plane surface
                    the MCP tool catalog is derived from; manifest advertises admin contract v1)
  geoprocessing     GET /rest/services?f=json includes a GP    -> a GPServer/GeoProcessing service is
                    catalogued (the surface the GP driver exercises), else blocked
  capability-manifest  GET /api/v1/capabilities/manifest        -> 200 + schemaVersion
                    honua.capability_manifest.v1 + every id in the committed expected-GA list
                    (e2e/expected-ga-manifest.json, honua-release#61) is supported=true. Genuinely
                    target-agnostic: the manifest's `supported` set is a static server declaration, not
                    seeded data, so it holds identically on a terraform-provisioned cell or
                    https://demo.honua.io. `available` is only ASSERTED when an authenticated fetch (an
                    admin X-API-Key) is supplied — unauthenticated callers get available counts as
                    evidence only, since availability legitimately depends on entitlement/policy this
                    check has no key to exercise.

The extended seam drivers live in runner/cloud.py and run before cloud teardown.

`fetch` is injectable so the result-normalisation is unit-testable without a live server.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import expected_ga_observation as ego

E2E_DIR = Path(__file__).resolve().parent
EXPECTED_GA_PATH = E2E_DIR / "expected-ga-manifest.json"
PLATFORM_MANIFEST_PATH = E2E_DIR.parent / "platform-manifest.yaml"
CAPABILITY_MANIFEST_SCHEMA = "honua.capability_manifest.v1"


@dataclass
class HttpResponse:
    status: int
    body: str
    headers: dict = field(default_factory=dict)   # lower-cased header names -> value


@dataclass
class CheckResult:
    name: str
    status: str            # pass | fail | blocked
    why: str = ""
    evidence: dict = field(default_factory=dict)

    def key(self) -> tuple[str, str]:
        """The parity-comparable signature — name + verdict (not the free-text why/timing)."""
        return (self.name, self.status)


Fetcher = Callable[[str], HttpResponse]

# honua-release#128 — the endpoint-unreachable verdict.
#
# This harness uses `blocked` for exactly one thing: a probe that had no INPUT to work with — no admin
# API key, no seeded service/tile id, no cloud harness image. That is an honest "unprovable here",
# because the missing thing is ours to supply and its absence says nothing about the candidate.
#
# An endpoint that does not answer is a different animal. The deployment IS the subject of the test, so
# a probe that cannot reach it has not failed to run — it has found a defect. Reporting that as
# `blocked` makes a broken deployment indistinguishable from a deliberately unconfigured probe, which
# is how the aws-ecs cell reported a passing verdict for its entire life while asserting nothing: its
# ALB security group never admitted the runner, every probe timed out, every probe said `blocked`, and
# the cell went green. So unreachability is a FAIL, and it carries a machine-readable evidence flag so
# a caller can tell this failure ("the thing under test never answered") from a behavioural one
# ("it answered wrongly") without parsing prose.
ENDPOINT_UNREACHABLE_EVIDENCE = "endpointUnreachable"


def unreachable(name: str, why: str = "endpoint unreachable", **evidence) -> CheckResult:
    """A FAIL for `name` because the endpoint under test never answered. See the note above."""
    return CheckResult(name, "fail", why, {ENDPOINT_UNREACHABLE_EVIDENCE: True, **evidence})


def is_endpoint_unreachable(result: CheckResult) -> bool:
    """True when `result` failed because the endpoint never answered, not because it misbehaved."""
    return bool(result.evidence.get(ENDPOINT_UNREACHABLE_EVIDENCE))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError carrying the 3xx status and its Location header


def make_fetch(headers: dict[str, str] | None = None, timeout: float = 15.0, *,
               follow_redirects: bool = True) -> Fetcher:
    """A `Fetcher` factory that attaches request headers (e.g. an admin `X-API-Key`) and captures
    response headers (lower-cased). Used for authenticated canonical-check calls and the demo-canary
    probe set (e2e/canary_probes.py) — kept here so every caller shares one HTTP implementation.
    follow_redirects=False returns a 3xx as-is (status and Location) instead of following it."""
    hdrs = dict(headers or {})
    open_url = (urllib.request.urlopen if follow_redirects
                else urllib.request.build_opener(_NoRedirect).open)

    def _fetch(url: str) -> HttpResponse:
        req = urllib.request.Request(url, headers=hdrs)
        try:
            with open_url(req, timeout=timeout) as r:
                return HttpResponse(r.status, r.read().decode("utf-8", "replace"),
                                    {k.lower(): v for k, v in r.getheaders()})
        except urllib.error.HTTPError as e:  # a non-2xx still carries a status + body
            body = e.read().decode("utf-8", "replace") if e.fp else ""
            hdrs_out = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
            return HttpResponse(e.code, body, hdrs_out)
        except (urllib.error.URLError, OSError, ValueError) as e:
            return HttpResponse(0, f"transport error: {e}")

    return _fetch


def _default_fetch(url: str) -> HttpResponse:
    return make_fetch()(url)


def load_expected_ga(path: str | Path | None = None) -> dict | None:
    """Load the committed expected-GA manifest (e2e/expected-ga-manifest.json by default).

    Never raises — returns None on anything missing/unreadable/malformed so callers fail CLOSED to
    `blocked`, never a fake pass on a manifest that can't be trusted.
    """
    p = Path(path) if path else EXPECTED_GA_PATH
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("expectedGa"), list):
        return None
    return data


def load_frozen_server(path: str | Path | None = None) -> dict:
    """Read the candidate components.honua-server frozen in the platform manifest ({} when unreadable)."""
    try:
        import yaml
        data = yaml.safe_load((Path(path) if path else PLATFORM_MANIFEST_PATH).read_text(encoding="utf-8")) or {}
        server = (data.get("components") or {}).get("honua-server")
        return server if isinstance(server, dict) else {}
    except (OSError, UnicodeDecodeError, AttributeError, TypeError, ValueError, yaml.YAMLError):
        return {}


def _is_esri_error_envelope(body: str) -> bool:
    """True when `body` is a GeoServices `{"error":{"code":<int>,...}}` envelope — the same narrow
    shape the SDK guards use (honua-sdk-python#122 / honua-sdk-js#309)."""
    try:
        obj = json.loads(body)
    except (ValueError, TypeError):
        return False
    err = obj.get("error") if isinstance(obj, dict) else None
    return isinstance(err, dict) and isinstance(err.get("code"), int) and not isinstance(err.get("code"), bool)


def check_health(endpoint: str, fetch: Fetcher) -> CheckResult:
    base = endpoint.rstrip("/")
    r = fetch(base + "/healthz")
    if r.status == 200:
        return CheckResult("health", "pass", "GET /healthz -> 200")
    if r.status == 0:
        return unreachable("health", f"endpoint unreachable ({r.body})")
    if r.status == 404:
        # Plain /healthz is Development-only (Honua.ServiceDefaults MapDefaultEndpoints) — a
        # Production/Staging deploy (any real cloud cell, or https://demo.honua.io) 404s here by
        # design (2026-07-20/honua-release#61 finding). Fall back to the always-registered
        # /healthz/live + /healthz/ready pair before calling this a fail.
        live = fetch(base + "/healthz/live")
        ready = fetch(base + "/healthz/ready")
        if live.status == 0 or ready.status == 0:
            return unreachable("health", "endpoint unreachable on /healthz/live or /healthz/ready")
        if live.status == 200 and ready.status == 200:
            return CheckResult("health", "pass",
                               "GET /healthz -> 404 (Development-only route) but "
                               "/healthz/live + /healthz/ready -> 200")
        return CheckResult("health", "fail",
                           f"/healthz -> 404 and /healthz/live -> {live.status}, /healthz/ready -> {ready.status}",
                           {"healthz": 404, "live": live.status, "ready": ready.status})
    return CheckResult("health", "fail", f"GET /healthz -> {r.status}", {"status": r.status})


def check_geoservices_error_surfacing(endpoint: str, fetch: Fetcher) -> CheckResult:
    # A query against a non-existent service/layer with a deliberately malformed predicate. The
    # GeoServices REST convention (which honua-server implements) returns HTTP 200 with an {error} envelope.
    url = endpoint.rstrip("/") + "/rest/services/__honua_parity_missing__/FeatureServer/0/query?where=1%3D1))&f=json"
    r = fetch(url)
    if r.status == 0:
        return unreachable("geoservices-error", f"endpoint unreachable ({r.body})")
    if r.status == 200 and _is_esri_error_envelope(r.body):
        return CheckResult("geoservices-error", "pass", "invalid query -> HTTP 200 + {error} envelope (GeoServices REST convention)")
    if _is_esri_error_envelope(r.body):
        # An error envelope on a non-200 is acceptable too (still surfaced); record the status for parity.
        return CheckResult("geoservices-error", "pass", f"invalid query -> {r.status} + {{error}} envelope",
                           {"status": r.status})
    return CheckResult("geoservices-error", "fail",
                       f"invalid query did not return a GeoServices error envelope (status={r.status})",
                       {"status": r.status, "body_head": r.body[:200]})


def check_service_catalog(endpoint: str, fetch: Fetcher) -> CheckResult:
    r = fetch(endpoint.rstrip("/") + "/rest/services?f=json")
    if r.status == 0:
        return unreachable("service-catalog", f"endpoint unreachable ({r.body})")
    if r.status != 200:
        return CheckResult("service-catalog", "fail", f"GET /rest/services -> {r.status}", {"status": r.status})
    try:
        obj = json.loads(r.body)
    except (ValueError, TypeError):
        return CheckResult("service-catalog", "fail", "catalog is not valid JSON")
    if not isinstance(obj, dict):
        return CheckResult("service-catalog", "fail", "catalog JSON is not an object")
    return CheckResult("service-catalog", "pass", "GET /rest/services -> 200 + JSON catalog object")


def check_admin_capabilities(endpoint: str, fetch: Fetcher) -> CheckResult:
    """The admin/control-plane capabilities envelope (manifest: admin contract v1). The MCP tool
    catalog is derived from this surface, so a target that can't advertise capabilities can't host a
    coherent MCP layer — this is the target-agnostic HTTP proxy for 'MCP is wireable here'."""
    r = fetch(endpoint.rstrip("/") + "/api/v1/admin/capabilities?f=json")
    if r.status == 0:
        return unreachable("capabilities", f"endpoint unreachable ({r.body})")
    if r.status != 200:
        return CheckResult("capabilities", "fail", f"GET /api/v1/admin/capabilities -> {r.status}",
                           {"status": r.status})
    try:
        obj = json.loads(r.body)
    except (ValueError, TypeError):
        return CheckResult("capabilities", "fail", "capabilities is not valid JSON")
    if not isinstance(obj, dict):
        return CheckResult("capabilities", "fail", "capabilities JSON is not an object")
    return CheckResult("capabilities", "pass", "GET /api/v1/admin/capabilities -> 200 + JSON envelope")


def check_geoprocessing(endpoint: str, fetch: Fetcher) -> CheckResult:
    """The Geoprocessing surface the GP driver exercises. At the target-agnostic HTTP layer we assert a
    GP service is catalogued (GPServer / a `geoprocessing` service type). Absent => blocked (the catalog
    is reachable but GP isn't exposed on this deploy), never a fake pass."""
    r = fetch(endpoint.rstrip("/") + "/rest/services?f=json")
    if r.status == 0:
        return unreachable("geoprocessing", f"endpoint unreachable ({r.body})")
    if r.status != 200:
        return CheckResult("geoprocessing", "fail", f"GET /rest/services -> {r.status}", {"status": r.status})
    body_l = r.body.lower()
    if "gpserver" in body_l or "geoprocessing" in body_l:
        return CheckResult("geoprocessing", "pass", "service catalog advertises a GPServer / geoprocessing service")
    return CheckResult("geoprocessing", "blocked",
                       "catalog reachable but no GPServer/geoprocessing service advertised on this target")


def _authenticated_manifest_verdict(ar: HttpResponse, checked: list[tuple[str, str]],
                                    availability_checked: list[tuple[str, str]]) -> tuple[str, str, dict]:
    """Authenticated leg of check_capability_manifest as (status, detail, evidence to add). Each id is a
    (policy id, id the public leg resolved) pair; every checked id must be supported=true and, unless
    availability-gated, available=true."""
    if ar.status != 200:
        return "fail", f"authenticated GET /api/v1/capabilities/manifest -> {ar.status}", {"authenticated": False}
    acaps = None
    try:
        aobj = json.loads(ar.body)
        if isinstance(aobj, dict):
            acaps = aobj.get("capabilities")
    except (ValueError, TypeError):
        pass
    if not isinstance(acaps, list):
        return "fail", "authenticated manifest is not valid JSON / missing capabilities[]", {"authenticated": False}
    aby_id = {c.get("id"): c for c in acaps if isinstance(c, dict) and c.get("id")}
    # An expected-GA id entirely OMITTED from the authenticated manifest is exactly as bad as one
    # present with available != true — both must fail, not silently drop out of `unavailable`.
    # The authenticated leg answers with the id the public leg resolved, never its own choice.
    unavailable = sorted(i for i, pid in availability_checked if aby_id.get(pid, {}).get("available") is not True)
    avail_auth = sum(1 for _, pid in availability_checked if aby_id.get(pid, {}).get("available") is True)
    auth_evidence = {"authenticated": True, "availableCountAuthenticated": avail_auth}
    if unavailable:
        return "fail", f"expected-GA ids not available=true when authenticated: {unavailable}", auth_evidence
    # The authenticated manifest must not contradict the public one: every checked id, gated or
    # not, must still be present and supported=true there. Gating relaxes only available=true.
    auth_unsupported = sorted(i for i, pid in checked if aby_id.get(pid, {}).get("supported") is not True)
    if auth_unsupported:
        return ("fail", f"expected-GA ids missing or not supported=true when authenticated: {auth_unsupported}",
                auth_evidence)
    return ("pass",
            f"{len(checked)} expected-GA ids supported; "
            f"{avail_auth}/{len(availability_checked)} availability-asserted ids available "
            f"(authenticated; {len(checked) - len(availability_checked)} availability-gated)",
            auth_evidence)


def check_capability_manifest(endpoint: str, fetch: Fetcher, *, expected: dict | None = None,
                              authenticated_fetch: Fetcher | None = None,
                              frozen_server_sha: str | None = None,
                              enforcement: str = "bootstrap",
                              observation: dict | None = None,
                              frozen_server: dict | None = None) -> CheckResult:
    """Live capability-manifest check (honua-release#61): GET {endpoint}/api/v1/capabilities/manifest
    and assert every id in the committed expected-GA list (e2e/expected-ga-manifest.json, minus its
    `excluded` — reviewed surfaces that are deliberately gated or experimental) is
    `supported=true`. When `authenticated_fetch` is supplied (an admin-X-API-Key-bearing Fetcher) the
    SAME ids must additionally be `available=true` (except the file's `availabilityGated` ids, which
    stay asserted `supported=true` only); unauthenticated callers get an `available` count as
    evidence only (never asserted — availability legitimately depends on entitlement/policy this check
    has no key to exercise).

    `expected` overrides the committed file for tests; `None` loads e2e/expected-ga-manifest.json — a
    missing/malformed file reports BLOCKED, never a fake pass. A present file whose `expectedGa` is
    missing or empty is a hard FAIL, never "0 expected-GA ids" passing. Before trusting that list, the generated
    observation (e2e/expected-ga-observation.json, tools/expected_ga_snapshot.py) must be bound to the
    candidate's components.honua-server: server sha, image index digest and booted child digest. A
    missing, unbound or mismatched observation always FAILS, independent of enforcement mode
    (honua-release#183). `frozen_server` defaults to the platform manifest's server; a bare
    `frozen_server_sha` naming another server has no known digest, so it cannot bind.
    """
    url = endpoint.rstrip("/") + "/api/v1/capabilities/manifest"
    r = fetch(url)
    if r.status == 0:
        return unreachable("capability-manifest", f"endpoint unreachable ({r.body})")
    if r.status != 200:
        return CheckResult("capability-manifest", "fail",
                           f"GET /api/v1/capabilities/manifest -> {r.status}", {"status": r.status})
    try:
        obj = json.loads(r.body)
    except (ValueError, TypeError):
        return CheckResult("capability-manifest", "fail", "manifest is not valid JSON")
    if not isinstance(obj, dict):
        return CheckResult("capability-manifest", "fail", "manifest JSON is not an object")
    schema = obj.get("schemaVersion")
    if schema != CAPABILITY_MANIFEST_SCHEMA:
        return CheckResult("capability-manifest", "fail",
                           f"unexpected schemaVersion {schema!r} (want {CAPABILITY_MANIFEST_SCHEMA!r})")
    caps = obj.get("capabilities")
    if not isinstance(caps, list):
        return CheckResult("capability-manifest", "fail", "manifest has no capabilities[] array")
    by_id = {c.get("id"): c for c in caps if isinstance(c, dict) and c.get("id")}

    if expected is None:
        expected = load_expected_ga()
    if expected is None:
        return CheckResult("capability-manifest", "blocked",
                           f"schemaVersion ok ({len(caps)} capabilities advertised) but "
                           f"{EXPECTED_GA_PATH.name} is missing/unreadable — cannot assert GA coverage",
                           {"schemaVersion": schema, "totalCapabilities": len(caps)})

    if frozen_server is None:
        frozen_server = load_frozen_server()
        if frozen_server_sha and frozen_server.get("sha") != frozen_server_sha:
            frozen_server = {"sha": frozen_server_sha}
    if observation is None:
        observation = ego.load_json(ego.OBSERVATION_PATH)
    binding = ego.binding_errors(observation, frozen_server)
    if binding:
        bound = (observation or {}).get("boundCandidate") if isinstance(observation, dict) else None
        bound = bound if isinstance(bound, dict) else {}
        return CheckResult(
            "capability-manifest", "fail",
            "expected-GA snapshot is not bound to the candidate: " + "; ".join(binding),
            {"observedServerSha": bound.get("serverSha") or "", "observedIndexDigest": bound.get("imageIndexDigest") or "",
             "frozenServerSha": frozen_server.get("sha") or "", "frozenServerDigest": frozen_server.get("digest") or "",
             "enforcement": enforcement},
        )

    # A missing or empty expectedGa used to become [] and pass as "0 expected-GA ids". That is a
    # vacuous pass: the manifest can advertise nothing and still look green. Refuse it.
    raw_ids = expected.get("expectedGa") if isinstance(expected, dict) else None
    if not isinstance(raw_ids, list) or not any(isinstance(item, str) and item.strip() for item in raw_ids):
        return CheckResult(
            "capability-manifest", "fail",
            "expectedGa is missing or empty; refusing a vacuous capability pass",
            {"schemaVersion": schema, "totalCapabilities": len(caps), "expectedGaCount": 0,
             "enforcement": enforcement},
        )

    expected_ids = [i for i in raw_ids if isinstance(i, str)]
    excluded_ids = {e.get("id") for e in (expected.get("excluded") or []) if isinstance(e, dict) and e.get("id")}
    checked = [i for i in expected_ids if i not in excluded_ids]
    # `availabilityGated` ids stay in the supported=true assertion but are not asserted
    # available=true: the candidate supports them yet a bare deployment leaves them off by
    # configuration or dependency (the entry's reason says which). Unlike `excluded`, a gated id
    # that stops being advertised or supported still fails.
    gated_ids = {e.get("id") for e in (expected.get("availabilityGated") or [])
                 if isinstance(e, dict) and e.get("id")}
    availability_checked = [i for i in checked if i not in gated_ids]

    # A declared predecessor (a renamed id) answers for its policy id only when the
    # server does not advertise the policy id itself; a malformed declaration refuses outright.
    shape = ego.predecessor_errors(expected)
    if shape:
        return CheckResult("capability-manifest", "fail", "; ".join(shape),
                           {"schemaVersion": schema, "totalCapabilities": len(caps), "enforcement": enforcement})
    legacy = ego.legacy_ids(expected)
    public_id = {i: ego.resolve_id(i, by_id, legacy) for i in checked}
    missing = sorted(i for i in checked if public_id[i] not in by_id)
    unsupported = sorted(i for i in checked
                         if public_id[i] in by_id and by_id[public_id[i]].get("supported") is not True)
    available_count = sum(1 for i in checked if by_id.get(public_id[i], {}).get("available") is True)

    evidence = {"schemaVersion": schema, "totalCapabilities": len(caps), "expectedGaCount": len(checked),
               "excludedCount": len(excluded_ids), "availabilityGatedCount": len(gated_ids & set(checked)),
               "availableCountUnauthenticated": available_count}

    if missing:
        return CheckResult("capability-manifest", "fail",
                           f"expected-GA ids missing from manifest: {missing}", evidence)
    if unsupported:
        return CheckResult("capability-manifest", "fail",
                           f"expected-GA ids not supported=true: {unsupported}", evidence)

    if authenticated_fetch is not None:
        status, detail, auth_evidence = _authenticated_manifest_verdict(
            authenticated_fetch(url), [(i, public_id[i]) for i in checked],
            [(i, public_id[i]) for i in availability_checked])
        evidence.update(auth_evidence)
        return CheckResult("capability-manifest", status, detail, evidence)

    return CheckResult("capability-manifest", "pass",
                       f"{len(checked)} expected-GA ids all supported=true "
                       f"({available_count}/{len(checked)} also available=true, unauthenticated)", evidence)


# The slim parity set every deploy target must exhibit identically (HTTP-level, data-independent).
# capability-manifest is deliberately NOT in this list — run_canonical appends it explicitly so it can
# thread an optional authenticated_fetch/expected_ga override through without changing this signature.
CANONICAL_CHECKS = [check_health, check_geoservices_error_surfacing, check_service_catalog,
                    check_admin_capabilities, check_geoprocessing]


def run_canonical(endpoint: str, fetch: Fetcher | None = None, *,
                  authenticated_fetch: Fetcher | None = None,
                  expected_ga: dict | None = None,
                  frozen_server_sha: str | None = None,
                  enforcement: str = "bootstrap",
                  platform_release: str | None = None,
                  observation: dict | None = None) -> list[CheckResult]:
    """Run the canonical parity set — plus the live capability-manifest check (honua-release#61) —
    against a deployed endpoint. The optional inputs, including bootstrap/strict enforcement, pass
    straight through to `check_capability_manifest` and default to committed-file bootstrap behaviour."""
    f = fetch or _default_fetch
    results = [check(endpoint, f) for check in CANONICAL_CHECKS]
    results.append(check_capability_manifest(endpoint, f, expected=expected_ga,
                                             authenticated_fetch=authenticated_fetch,
                                             frozen_server_sha=frozen_server_sha,
                                             enforcement=enforcement, observation=observation))
    from licensing import validate_disabled
    if platform_release is None:
        try:
            import yaml
            platform_release = yaml.safe_load(PLATFORM_MANIFEST_PATH.read_text())["platformRelease"]
        except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
            results.append(CheckResult("licensing-disabled", "fail", "cannot resolve candidate platform release"))
            return results
    if not isinstance(platform_release, str) or not platform_release:
        results.append(CheckResult("licensing-disabled", "fail", "candidate platform release is missing"))
        return results
    if platform_release != "2026.1" and not platform_release.startswith(("2026.1-", "2026.1.")):
        return results
    response = (authenticated_fetch or f)(endpoint.rstrip("/") + "/api/v1/admin/license")
    try:
        if response.status != 200:
            raise ValueError(f"admin license status returned HTTP {response.status}")
        validate_disabled(json.loads(response.body))
        results.append(CheckResult("licensing-disabled", "pass", "admin license mode: disabled"))
    except (ValueError, TypeError) as exc:
        results.append(CheckResult("licensing-disabled", "fail", str(exc)))
    return results
