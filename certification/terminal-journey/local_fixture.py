"""Short-lived journey principals; private material never enters evidence.

Local Docker mints them against the isolated compose stack, which also injects an ephemeral
JWT signing key for the second-tenant bearer. A cloud cell (`aws-ecs`, `aws-serverless`, `aws-eks`) mints
the same API keys through the cell's admin REST API with the cell's bootstrap credential and
revokes them when the run ends. The opt-in cloud tenant profile instead signs the author and
second-tenant bearers with the run-owned issuer delivered by the encrypted handoff; defaults
continue to document the second tenant as unavailable.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path

import discovery
import probes
from agent_key import AGENT_GRANT, API_KEYS, KeyRequest, admit_listed_key, is_admitted, issue_key
from transport import ExecutionError, Transport

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from e2e.targets.base import ProvisionError  # noqa: E402
from e2e.targets.managed_custody import (  # noqa: E402
    CONNECTION_ENV, KEY_RING_ENV, SIGNER_ARN_ENV, SIGNER_ID_ENV, AwsManagedCustody, aws_transcript_signing_key,
)

TLS_CERT_SCRIPT = ROOT / "e2e" / "harness" / "lib" / "tls-cert.sh"
STUDIO_AI_ENV = "HONUA_CANARY_STUDIO_AI_ENABLED"
CANARY_AWS_CREDENTIALS = tuple("HONUA_CANARY_AWS_" + name for name in (
    "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "SESSION_TOKEN",
))

ISSUER = "https://terminal-journey.invalid"
AUDIENCE = "terminal-journey"
# The operator is the person who connects, uploads and reads back as a full admin. The agent makes
# the operator's tool calls: /mcp accepts only an agent's credential. The proposer is the
# Studio author, also an agent, and must NOT resolve to the `admin` role: an admin caller publishes
# immediately (StudioProposePublicationTool PublishImmediately) and stage 7 would never
# observe a durable AwaitingApproval proposal. The approver is a separate principal
# holding only `admin:approve`. The viewer is minted before the journey service exists, and the
# candidate refuses a resource grant naming an absent service, so it reads every service.
GRANTS = {"operator": ["admin:write"], "agent": ["agent", "admin:write"],
          "proposer": ["agent", "write:journey"], "approver": ["admin:approve"], "viewer": ["read:*"]}
# API keys carry only server-stamped roles (ApiKeyAuthenticationHandler), and the server refuses
# a stored role under any name it stamps (honua-server ReservedRoleNames), so an API key cannot
# hold StudioDraft grants on a server that reserves them. Where the run signs its own author
# (local Docker, a declared cloud tenant fixture) the author is a bearer carrying this
# fixture-owned role, which receives the StudioDraft grants below.
AUTHOR_ROLE = "journey-studio-author"
# A cloud cell trusts no issuer the harness holds a key for unless its tenant fixture is
# declared, so there the proposer stays a `write:journey` key and its grants go on the role the
# server stamps on it. A server that reserves this name refuses the grant.
KEY_AUTHOR_ROLE = "layer-write-key"
AUTHOR_GRANTS = [{"service": "StudioDraft", "layer": "*", "operation": operation}
                 for operation in ("Create", "Read", "Update", "Publish")]
# Targets whose principals are minted through the candidate's own admin API.
CLOUD_KINDS = ("aws-ecs", "aws-serverless", "aws-eks")
MINTED_KINDS = ("local-docker", *CLOUD_KINDS)
# API keys resolve to the server's default tenant. The author must share that tenant for
# the approver to read and approve the proposal. The separate signed bearer tests isolation.
TENANT_FIXTURE = {"schema": "honua-cloud-tenant-fixture/v1", "issuer": ISSUER, "audience": AUDIENCE,
                  "subject": "journey-author", "role": AUTHOR_ROLE,
                  "authorTenant": "public", "otherTenant": "journey-other-tenant"}


def validate_tenant_signing_key(signing_key):
    """Private, run-owned key received only through the encrypted cloud handoff."""
    if not isinstance(signing_key, str) or not re.fullmatch(r"[0-9a-f]{64}", signing_key):
        raise ValueError("cloud tenant signing key must contain 32 random bytes encoded as hex")
    return signing_key


# Each run-minted key is revoked with at most this many requests (see revoke).
REVOKE_ATTEMPTS = 2
KEY_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}\Z")


def _path(workdir):
    return Path(workdir) / "private-principals.json"


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Set permissions before writing any credential bytes.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream)


def restore_datasource_environment(target):
    """Restore the public isolated Compose fixture in every driver process.

    Driver operations are separate subprocesses, so setup's environment does not
    reach later SDK calls. Cloud references must still come from their sealed
    handoff; never give a cloud target the local fixture default.
    """
    if target.get("kind") == "local-docker":
        os.environ.setdefault("HONUA_JOURNEY_DATASOURCE_PASSWORD", "honua")


def prepare_style_catalog(target, transport):
    """Install the authored input preset, without applying it to any layer.

    The model needs the same catalog input as the deterministic driver. It must
    still discover, select and apply it, and prove the actual rendered pixels.
    The deterministic driver keeps its unconditional create and HTTP 201 check:
    a cloud retry must not pass by reusing a prior attempt's retained style.
    Never replace a pre-existing catalog document with different content.
    """
    fixture = target.get("execution") or {}
    style_id, style = fixture.get("styleId"), fixture.get("style")
    if (not isinstance(style_id, str) or not KEY_ID.fullmatch(style_id)
            or not isinstance(style, dict)):
        raise ExecutionError("prepare style catalog", "authored style fixture is unavailable")
    path = "/ogc/styles/" + style_id
    headers = {"Accept": "application/vnd.mapbox.style+json"}
    raw, status = transport.http("GET", path, principal="operator", expected=(200, 404), extra_headers=headers)
    if status == 404:
        transport.http("POST", "/ogc/styles", principal="operator", body=style, expected=(201,),
                       extra_headers={"X-Style-Id": style_id})
        raw, _ = transport.http("GET", path, principal="operator", extra_headers=headers)
    try:
        observed = json.loads(raw)
    except (ValueError, TypeError) as exc:
        raise ExecutionError("prepare style catalog", "candidate did not return a style document") from exc
    if observed != style:
        raise ExecutionError("prepare style catalog", "candidate style differs from the authored fixture")


def compose_env(target, workdir):
    if target.get("kind") != "local-docker":
        return {}
    env = _compose_custody_env()
    path = _path(workdir)
    if not path.exists():
        _save(path, {"signingKey": secrets.token_urlsafe(48), "keys": {}})
    secret = json.loads(path.read_text())["signingKey"]
    restore_datasource_environment(target)
    env.update({"HONUA_JOURNEY_SIGNING_KEY": secret,
                "HONUA_JOURNEY_REPLICA_PORT": str(replica_port(target))})
    if "httpsPort" in target["compose"]:
        env.update({"HONUA_JOURNEY_TLS_DIR": str(tls_certificate_dir(workdir)),
                    target["compose"]["httpsPortEnv"]: str(https_port(target))})
    return env


def _compose_custody_env():
    names = (*CANARY_AWS_CREDENTIALS, KEY_RING_ENV, CONNECTION_ENV, SIGNER_ID_ENV, SIGNER_ARN_ENV)
    env = {name: os.environ.get(name, "").strip() for name in names}
    studio_ai = os.environ.get(STUDIO_AI_ENV, "").strip().lower() == "true"
    if studio_ai or any(env.values()):
        missing = [name for name in names if not env[name]]
        if missing:
            raise ExecutionError("compose key custody", "required AWS settings: " + ", ".join(missing), blocked=True)
        try:
            custody = AwsManagedCustody.from_environment()
            aws_transcript_signing_key()
            if env[SIGNER_ARN_ENV].lower() in (custody.key_ring.lower(), custody.connection.lower()):
                raise ProvisionError(f"{SIGNER_ARN_ENV} must identify a separate signing key")
        except ProvisionError as exc:
            raise ExecutionError("compose key custody", str(exc), blocked=True) from exc
        return {**env, STUDIO_AI_ENV: str(studio_ai).lower(), "COMPOSE_PROFILES": "",
                "HONUA_JOURNEY_KMS_ENDPOINT": "", "HONUA_JOURNEY_AWS_IGNORE_ENDPOINTS": "true"}

    return {**env, STUDIO_AI_ENV: "false", "COMPOSE_PROFILES": "terminal-journey-test-kms",
            "HONUA_JOURNEY_KMS_ENDPOINT": "http://kms:4566", "HONUA_JOURNEY_AWS_IGNORE_ENDPOINTS": "false",
            CANARY_AWS_CREDENTIALS[0]: "test", CANARY_AWS_CREDENTIALS[1]: "test",
            KEY_RING_ENV: "arn:aws:kms:us-east-1:000000000000:key/11111111-1111-4111-8111-111111111111",
            CONNECTION_ENV: "arn:aws:kms:us-east-1:000000000000:key/22222222-2222-4222-8222-222222222222"}


def _configured_port(target, name):
    cfg = target["compose"]
    port = int(os.environ.get(cfg[name + "Env"], cfg[name]))
    if not 1 <= port <= 65535:
        raise ExecutionError(name, "configured port is outside the TCP range")
    return port


def replica_port(target):
    return _configured_port(target, "replicaPort")


def https_port(target):
    return _configured_port(target, "httpsPort")


def tls_certificate_dir(workdir):
    """A throwaway self-signed localhost certificate for the server's HTTPS endpoint, per run."""
    directory = Path(workdir) / "tls"
    if subprocess.run(["bash", str(TLS_CERT_SCRIPT), str(directory)], capture_output=True, check=False).returncode:
        raise ExecutionError("tls certificate", "could not write the run's HTTPS certificate", blocked=True)
    return directory


def human_approval_channel(target, workdir):
    """Where and as whom a person approves on this target: the HTTPS endpoint and the bootstrap password.

    The server mints a password session only over HTTPS, so a target without an HTTPS port has none.
    """
    if target.get("kind") != "local-docker" or "httpsPort" not in (target.get("compose") or {}):
        return None
    password = _bootstrap(target)
    if not password:
        return None
    return {"baseUrl": f"https://localhost:{https_port(target)}", "password": password,
            "cafile": str(Path(workdir) / "tls" / "tls.crt")}


def replica_url(target):
    if target.get("kind") == "local-docker" and "replicaPort" in (target.get("compose") or {}):
        return f"http://127.0.0.1:{replica_port(target)}"
    return target.get("replicaBaseUrl")


# A cloud cell is reached through one endpoint. honua-server#5790 stamps every response with a
# stable per-instance `Honua-Instance` header, so re-reads through that endpoint show which
# instances answered. A candidate without the header leaves the cross-replica read unprovable.
INSTANCE_HEADER = "Honua-Instance"
REPLICA_UNPROVABLE_REASON = (
    "cross-replica read-after-write is unprovable on this cell: it is reached through one endpoint "
    "and the server returns no per-instance identity, so a re-read cannot be shown to come from "
    "another replica")
REPLICA_SERVER_NEED = ("honua-server#5790: the Honua-Instance per-instance response header, so a "
                       "cross-replica read can be observed through a single cell endpoint")
# Every re-read answered from one instance (one ECS task, one warm Lambda instance): the topology,
# not the server, kept the assertion from observing a second replica.
REPLICA_SINGLE_INSTANCE = ("cell topology: one serving instance answered every re-read; a "
                           "cross-replica read needs at least two")


def replica_unprovable_reason(server_sha=None):
    """The header-absent reason, naming the pinned candidate when it is known."""
    if isinstance(server_sha, str) and server_sha:
        return (f"{REPLICA_UNPROVABLE_REASON} (no {INSTANCE_HEADER} header on any re-read; "
                f"honua-server#5790 is not in the pinned candidate {server_sha})")
    return REPLICA_UNPROVABLE_REASON


def replica_topology(target):
    """The declared serving topology behind a cloud cell's single endpoint, or None.

    Only a cloud kind may re-read through its own endpoint, and only with a named topology.
    """
    topology = target.get("replicaTopology")
    if (target.get("kind") in CLOUD_KINDS and isinstance(topology, dict)
            and isinstance(topology.get("id"), str) and isinstance(topology.get("description"), str)):
        return {"id": topology["id"], "description": topology["description"]}
    return None


def _bootstrap(target):
    return probes.resolve_env_default(target["adminPassword"]["env"], target["adminPassword"].get("default", ""))


# A validated bearer token is scope-governed: with no recognized honua.mcp.* scope the server refuses
# every governed call as insufficient_scope (OperatorScopeAuthorizer), so the run-signed proposer could
# never reach stage 6 (e2e-cloud-aws run 39746615094). These are exactly the proposer's operations:
# read, studio.draft.create (create), save-version (update) and create-publication-request (publish).
# Approval stays with the separate approver principal. The other-tenant token carries the same scopes
# so its denial proves tenant isolation, not a missing scope.
TENANT_TOKEN_SCOPE = "honua.mcp.read honua.mcp.create honua.mcp.update honua.mcp.publish"


def _tenant_token(signing_key, claims):
    """A bearer for the caller named by `claims`: sub, tenant_id, role, and client_type when that caller is an agent."""
    def encode(value):
        return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=")
    now = int(time.time())
    body = encode({"alg": "HS256", "typ": "JWT"}) + b"." + encode({
        "iss": ISSUER, "aud": AUDIENCE, **claims, "scope": TENANT_TOKEN_SCOPE,
        "iat": now, "nbf": now, "exp": now + 300, "jti": secrets.token_hex(16)})
    signature = base64.urlsafe_b64encode(hmac.new(signing_key.encode(), body, hashlib.sha256).digest()).rstrip(b"=")
    return "Bearer " + (body + b"." + signature).decode()


def _studio_author_token(signing_key, tenant):
    return _tenant_token(signing_key, {"sub": TENANT_FIXTURE["subject"], "tenant_id": tenant, "role": AUTHOR_ROLE,
                                       "client_type": "agent"})


def _other_tenant_token(signing_key):
    return _tenant_token(signing_key, {"sub": "journey-other-tenant", "tenant_id": "journey-other", "role": "user",
                                       "client_type": "agent"})


def _mint_key(transport, name, grants):
    def create(body):
        raw, _ = transport.http("POST", API_KEYS + "/", principal="bootstrap", expected=(201,), body=body)
        return json.loads(raw)["data"]
    try:
        issued = issue_key(create, KeyRequest(name, tuple(grants)))
    except ValueError as exc:
        raise ExecutionError("mint journey principals", str(exc)) from exc
    if not KEY_ID.match(issued.id):
        raise ExecutionError("mint journey principals", "candidate returned no bounded key identity")
    return issued.id, issued.secret


def _admit_agents(target, base_url, keys):
    """Ask the candidate about the agent keys an earlier process of this run created."""
    unknown = [name for name, key in keys.items() if AGENT_GRANT in GRANTS[name] and not is_admitted(key)]
    if not unknown:
        return
    transport = Transport(base_url, None, None, ".", {"bootstrap": _bootstrap(target)})
    listing = transport.get_json(API_KEYS + "/", principal="bootstrap")
    for name in unknown:
        if admit_listed_key(listing, keys[name]) is None:
            raise ExecutionError("resolve journey principals", f"candidate lists no active agent key for {name}")


@contextlib.contextmanager
def discovery_agent_key(target, base_url):
    """An agent key for the setup discovery, which runs before the journey principals exist."""
    transport = Transport(base_url, None, None, ".", {"bootstrap": _bootstrap(target)})
    key_id, key = _mint_key(transport, "journey-setup-discovery-" + secrets.token_hex(4), GRANTS["agent"])
    try:
        yield key
    finally:
        # Best effort: the key expires within the hour, and its revocation must not replace the
        # trace of the discovery it served.
        trace = dict(discovery.TRACE)
        with contextlib.suppress(ExecutionError):
            transport.http("POST", f"/api/v1/admin/api-keys/{key_id}/revoke", principal="bootstrap", expected=(200,))
        discovery.TRACE.update(trace)


def credentials(target, workdir, base_url, *, mint=False, tenant_signing_key=None):
    refs = target.get("principals") or {}
    resolved = {name: probes.resolve_env_default(ref, "") for name, ref in refs.items()}
    kind = target.get("kind")
    path = _path(workdir)
    if (mint or tenant_signing_key is not None) and kind in CLOUD_KINDS and not path.exists():
        # API key state only. The opt-in signing key stays in Python memory.
        _save(path, {"keys": {}, "keyIds": {}})
    if kind not in MINTED_KINDS or not path.exists():
        return resolved
    private = json.loads(path.read_text())
    tenant_fixture = target.get("tenantFixture")
    if tenant_fixture is not None and (tenant_fixture != TENANT_FIXTURE or tenant_signing_key is None):
        raise ExecutionError("tenant fixture", "the declared run-owned issuer has no sealed signing key")
    if tenant_fixture is not None:
        validate_tenant_signing_key(tenant_signing_key)
    signed_author = tenant_fixture is not None or bool(private.get("signingKey"))
    if mint:
        transport = Transport(base_url, None, None, workdir, {"bootstrap": _bootstrap(target)})
        _grant_author_role(transport, AUTHOR_ROLE if signed_author else KEY_AUTHOR_ROLE)
        for name, grants in GRANTS.items():
            if signed_author and name == "proposer":
                continue
            key_id, key = _mint_key(transport, f"journey-{Path(workdir).name}-{name}", grants)
            private["keys"][name] = key
            # Retained so the run can revoke what it minted; an id is not key material.
            private.setdefault("keyIds", {})[name] = key_id
            _save(path, private)
            effective = transport.get_json(f"/api/v1/admin/api-keys/{key_id}/effective-permissions", principal="bootstrap")["data"]
            if (sorted(effective["permissions"]) != sorted(grants) or effective["status"] != "active"
                    or effective["canAuthenticate"] is not True):
                raise ExecutionError("mint journey principals", "candidate effective permissions differ from fixture grants")
    _admit_agents(target, base_url, private["keys"])
    resolved.update(private["keys"])
    if tenant_fixture is not None:
        # Subject and role are identical. Only the signed tenant differs; every request gets a
        # fresh jti without weakening the candidate's token replay policy.
        for name, tenant in (("proposer", TENANT_FIXTURE["authorTenant"]),
                             ("other-tenant", TENANT_FIXTURE["otherTenant"])):
            resolved[name] = lambda tenant=tenant: _studio_author_token(tenant_signing_key, tenant)
    elif private.get("signingKey"):
        # A fresh single-use bearer avoids weakening the candidate's replay protection.
        resolved["proposer"] = lambda: _studio_author_token(private["signingKey"], TENANT_FIXTURE["authorTenant"])
        resolved["other-tenant"] = lambda: _other_tenant_token(private["signingKey"])
    return resolved


def revoke(target, workdir, base_url):
    """Best effort: revoke every API key this run minted on a cloud cell.

    Returns (revoked, failed) principal-name lists. Key material is never returned or logged;
    a key that could not be revoked still expires an hour after minting and dies with the cell.
    """
    path = _path(workdir)
    if target.get("kind") not in CLOUD_KINDS or not path.exists():
        return [], []
    try:
        key_ids = dict(json.loads(path.read_text()).get("keyIds") or {})
    except (OSError, ValueError, TypeError):
        return [], ["unreadable private principal state"]
    try:
        transport = Transport(base_url, None, None, workdir, {"bootstrap": _bootstrap(target)})
    except Exception:
        return [], sorted(key_ids)
    revoked, failed = [], []
    for name, key_id in sorted(key_ids.items()):
        # One retry: a single stalled request (API Gateway answered 503 after its 30 s integration
        # timeout on e2e-cloud-aws run 40832719280, aws-serverless) must not leave a key
        # live when the very next request succeeds. Revoking a revoked key is harmless.
        for attempt in range(REVOKE_ATTEMPTS):
            try:
                raw, _ = transport.http("POST", f"/api/v1/admin/api-keys/{key_id}/revoke",
                                        principal="bootstrap", expected=(200,))
                document = json.loads(raw)
                data = document.get("data", document) if isinstance(document, dict) else None
                if not isinstance(data, dict) or data.get("id") != key_id or data.get("status") != "revoked":
                    raise ExecutionError("revoke journey principal", "candidate did not report the key revoked")
                revoked.append(name)
                break
            except Exception:
                if attempt == REVOKE_ATTEMPTS - 1:
                    failed.append(name)
    return revoked, failed


def _grant_author_role(transport, role_name):
    roles = transport.get_json("/api/v1/admin/roles/", principal="bootstrap")["data"]
    existing = [role for role in roles if role.get("name") == role_name]
    if existing:
        role_id = existing[0]["roleId"]
    else:
        raw, _ = transport.http("POST", "/api/v1/admin/roles/", principal="bootstrap", expected=(201,),
                                body={"name": role_name, "description": "terminal journey Studio author"})
        role_id = json.loads(raw)["data"]["roleId"]
    raw, _ = transport.http("PUT", f"/api/v1/admin/roles/{role_id}/permissions", principal="bootstrap",
                            body={"permissions": AUTHOR_GRANTS})
    granted = {(g["service"], g["layer"], g["operation"]) for g in json.loads(raw)["data"]}
    if not {(g["service"], g["layer"], g["operation"]) for g in AUTHOR_GRANTS} <= granted:
        raise ExecutionError("grant Studio author role", "candidate did not persist the StudioDraft author grants")


def cleanup(workdir):
    _path(workdir).unlink(missing_ok=True)
