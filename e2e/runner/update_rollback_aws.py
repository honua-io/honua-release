"""Concrete AWS/Terraform/HTTP observations for the update/rollback producer.

Only the maintained server image receives the independent controller credentials. Candidate
clients never run here. Public results contain digests and counts, not DSNs, keys or log bodies.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import secrets
import struct
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path

from targets.managed_custody import CUSTODY_VAR

from .update_rollback import Api, DeployApi, ProofError, checked, digest, require


def centroid_workload(vertices=65536):
    """Reviewed symmetric polygon: independent centroid oracle is the literal origin.

    This is real work, not a hold hook. Fast completion is an honest failed handoff. A larger
    reviewed workload can be selected within the fixed request bound; no fabricated delay exists.
    """
    require(type(vertices) is int and 4 <= vertices <= 262144 and vertices % 4 == 0, "invalid centroid fixture size")
    points = [(10 * math.cos(2 * math.pi * i / vertices), 10 * math.sin(2 * math.pi * i / vertices))
              for i in range(vertices)]
    raw = struct.pack("<BIII", 1, 3, 1, vertices + 1)
    raw += b"".join(struct.pack("<dd", *point) for point in (*points, points[0]))
    return {"inputs": {"wkb": base64.b64encode(raw).decode(), "srid": "4326"}}


def env_key(line):
    """Match .NET's case-insensitive colon/double-underscore configuration names."""
    return line.partition("=")[0].replace(":", "__").lower()


# Hermetic retained-controller store (run-local, on the producer runner's loopback). Nothing is
# standing, so no schema drifts between pairs and an older controller image never meets a store
# a newer build migrated (honua-server#6477).
# Pinned by multi-arch index digest (tag noted for review): an upstream retag cannot change the
# bytes a pair's controller store runs on. The digest is recorded in the cell receipt.
CONTROLLER_STORE_IMAGES = {
    "postgis": "postgis/postgis@sha256:681931a625df344215e9b8998bf34daf146b6a395ceacee4439eb9c85869239f",  # 16-3.4-alpine
}
CONTROLLER_STORE_PORTS = {"postgis": 55432}
SEED_SCRIPT = Path(__file__).resolve().parents[1] / "harness/seed/seed.sh"
CONTROLLER_PORT, SCHEMA_PROBE_PORT, STORE_MIGRATOR_PORT = 18082, 18083, 18084
APPROVER_PERMISSIONS = ["admin:read", "admin:approve"]
# Keys an optional operator startup supplement may never set: the hermetic store, the derived
# target/release wiring, the bind address and the bootstrap credential are owned by the producer.
RESERVED_STARTUP_KEYS = ("connectionstrings__", "controlplane__", "aspnetcore_urls", "honua_admin_password",
                         "honua_skip_migrations", "licensing__mode", "aws_", "operations__secretchannel__",
                         "security__connectionencryption__masterkey", "auditlog__chainverification__key")


class SchemaMismatchError(ProofError):
    """Deterministic migration-set mismatch reported by a booted candidate's preflight."""


class AwsRuntime:
    def __init__(self, target, state, *, admin_key, serving_fixture, approval_key=None, controller_env=None,
                 mirror_repository=None, vertices=65536, workload_path=None, run=subprocess.run, sleep=time.sleep):
        self.target, self.state, self.run, self.sleep = target, state, run, sleep
        self.cell = state["cell"]
        self.api = Api(state["endpoint"], admin_key)
        # The approver is minted per run in the hermetic controller store (start_controller); an
        # externally supplied key is never trusted, because it cannot exist in a run-local store.
        self.approval_key, self.controller_env = None, controller_env
        self.store_containers, self._profile = [], None
        self.serving_fixture, self.mirror_repository = Path(serving_fixture), mirror_repository
        self.workload = centroid_workload(vertices)
        self.process_id = "geometry.centroid"
        self.workload_path, self.expected_feature = workload_path, None
        self.workload_binding = digest(json.dumps(self.workload, sort_keys=True, separators=(",", ":")).encode())
        self.submitted_job = None
        self.controller_name = None
        self.deploy = None
        self.updated = False
        self.probe_cleanup_failures = []

    def aws(self, *argv):
        return json.loads(checked(self.run, ["aws", *argv, "--region", self.target.region, "--output", "json"], "AWS observation or actuator failed", timeout=180))

    def output_value(self, name):
        root = self.target._workdir or self.target._iac_root()
        require(root is not None, "restored Terraform working directory missing")
        try:
            result = self.target._tf(root, "output", "-json", name)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ProofError("required Terraform output unavailable") from exc
        return json.loads(result.stdout)

    def prerequisites(self, prior, candidate):
        require(not self.target._root_declares(CUSTODY_VAR),
                "AWS retained update/rollback requires a separate managed custody restore proof; "
                "managed custody qualification is fresh-install only")
        require(self.state.get("ready") is True and self.state.get("provisionAttempted") is True,
                "restored ready baseline provisioning obligation required")
        require(bool(self.api.credential) and not self.api.credential.startswith("Bearer "),
                "owned application API key required")
        # Reuse the authored fixture parser/oracle used by the journey, never use the candidate's
        # response to define expected data. Both source script and publication manifest are hashed.
        self.fixture = fixture_binding(self.serving_fixture)
        expected = self.state.get("servingFixtureSha256")
        require(expected == hashlib.sha256(self.serving_fixture.read_bytes()).hexdigest(),
                "serving fixture does not match the sealed provision handoff")
        self.prior = prior
        if self.workload_path is not None:
            raw = Path(self.workload_path).read_bytes()
            binding = {"sha256": digest(raw)}
            require(prior.manifest.get("updateRollbackWorkload") == candidate.manifest.get("updateRollbackWorkload") == binding,
                    "reviewed GP workload bytes are not bound by both retained manifests")
            fixture = json.loads(raw)
            require(set(fixture) == {"schema", "processId", "execution", "expectedFeature"}
                    and fixture["schema"] == "honua.update-rollback-workload/v1"
                    and isinstance(fixture["processId"], str) and fixture["processId"].startswith("geometry.")
                    and all(c.islower() or c in ".-" for c in fixture["processId"])
                    and len(raw) <= 16 * 1024 * 1024 and isinstance(fixture["execution"], dict)
                    and set(fixture["execution"]) == {"inputs"} and isinstance(fixture["execution"]["inputs"], dict)
                    and isinstance(fixture["expectedFeature"], dict) and fixture["expectedFeature"].get("type") == "Feature",
                    "reviewed real GP workload contract is malformed")
            self.process_id, self.workload, self.expected_feature = fixture["processId"], fixture["execution"], fixture["expectedFeature"]
            self.workload_binding = digest(raw)
        self.journal = self.schema_journal()
        self.schema_probe(candidate)
        if self.cell != "aws-ecs/postgresql":
            self.start_controller(prior, candidate)

    def schema_journal(self, api=None):
        # The supported preflight computes BOTH directions of the live database/embedded-script
        # set difference. Empty pending + extra sets, with a successful plan, proves the database
        # matches this booted immutable build's migration set without opening database ingress.
        view = (api or self.api).get("/api/v1/admin/deploy/preflight?includeDiagnostics=true")
        migration = view.get("migration") if isinstance(view.get("migration"), dict) else {}
        plan_error = migration.get("planError")
        if migration.get("planAvailable") is not True or plan_error:
            detail = f": {plan_error}" if plan_error else ""
            raise ProofError(f"live database/immutable build migration plan unavailable{detail}")
        pending = migration.get("pendingScripts")
        extra = migration.get("executedButNotDiscoveredScripts")
        upgrade_required = migration.get("upgradeRequired")
        if upgrade_required is True or (isinstance(pending, list) and pending) or (isinstance(extra, list) and extra):
            raise SchemaMismatchError("live database/immutable build migration-set mismatch")
        if view.get("readyForCoordinatedDeploy") is not True:
            reason = view.get("reason") or view.get("status")
            detail = f": {reason}" if isinstance(reason, str) and reason else ""
            raise ProofError(f"deploy preflight not ready for coordinated deploy{detail}")
        if upgrade_required is not False or pending != [] or extra != []:
            raise ProofError("live database/immutable build migration-set comparison refused or incomplete")
        return {"method": "live-bidirectional-migration-plan", "pendingScripts": 0, "extraScripts": 0,
                "readyForCoordinatedDeploy": True}

    def schema_probe(self, candidate):
        """Boot the authenticated B image against the actual cell DB with migrations disabled.

        Only a /32 database ingress rule is added, never an image/alias/task/deploy mutation. The
        rule and probe are owned here and removed even when the compatibility check fails. The
        probe has no target catalog and receives no runner AWS credentials.
        Startup secret resolution uses only the explicitly approved controller role.
        """
        profile = self.startup_profile()
        connection = self.target._connection_string()
        parts = {k.strip().lower(): v.strip() for k, v in (p.split("=", 1) for p in connection.split(";") if "=" in p)}
        host, port = parts.get("host"), int(parts.get("port", "5432"))
        state = json.loads(self.target._tf(self.target._workdir, "show", "-json").stdout)
        def resources(module):
            yield from module.get("resources", [])
            for child in module.get("child_modules", []):
                yield from resources(child)
        databases = [r["values"] for r in resources(state["values"]["root_module"])
                     if r.get("type") == "aws_db_instance" and r.get("values", {}).get("address") == host]
        require(len(databases) == 1 and databases[0].get("publicly_accessible") is True
                and databases[0].get("vpc_security_group_ids"), "owned public cell database identity unavailable")
        cidr = self.target._host_cidr(os.environ.get("HONUA_AWS_RUNNER_CIDR", ""), "schema probe runner CIDR")
        rules, probe = [], "honua-schema-probe-" + str(os.getpid())
        self.schema_probe_name = probe
        try:
            for group in databases[0]["vpc_security_group_ids"]:
                # Do not revoke pre-existing admission. AWS rule IDs identify only rules this
                # invocation actually created, and describe-before-create avoids duplicate writes.
                existing = self.aws("ec2", "describe-security-group-rules", "--filters", "Name=group-id,Values=" + group).get("SecurityGroupRules", [])
                if any(r.get("IsEgress") is False and r.get("IpProtocol") == "tcp" and r.get("FromPort") == port
                       and r.get("ToPort") == port and r.get("CidrIpv4") == cidr for r in existing):
                    continue
                added = self.aws("ec2", "authorize-security-group-ingress", "--group-id", group,
                                 "--ip-permissions", json.dumps([{"IpProtocol": "tcp", "FromPort": port, "ToPort": port,
                                 "IpRanges": [{"CidrIp": cidr, "Description": "owned update rollback schema probe"}]}]))
                ids = [r["SecurityGroupRuleId"] for r in added.get("SecurityGroupRules", [])]
                require(bool(ids), "owned database admission identity unavailable")
                rules.extend((group, identity) for identity in ids)
            # Production startup only: no durable dispatch, no controller store.
            lines = list(profile)
            derived = {"ASPNETCORE_URLS": "http://127.0.0.1:%d" % SCHEMA_PROBE_PORT, "HONUA_ADMIN_PASSWORD": self.api.credential,
                       "ConnectionStrings__DefaultConnection": connection, "HONUA_SKIP_MIGRATIONS": "true", "Licensing__Mode": "Disabled"}
            keys = self.target._state_secrets(("master_key",))
            if len(keys) == 1:
                derived["Security__ConnectionEncryption__MasterKey"] = keys[0]
            derived.update(self.controller_credentials())
            with tempfile.NamedTemporaryFile(mode="w", prefix="honua-schema-", delete=False) as temporary:
                path = Path(temporary.name); path.chmod(0o600)
                # Derived values (the cell's own master key, credentials) replace profile defaults.
                owned = {key.lower() for key in derived}
                lines = [line for line in lines if env_key(line) not in owned]
                temporary.write("\n".join(lines + [key + "=" + str(value) for key, value in derived.items()]) + "\n")
            try:
                checked(self.run, ["docker", "run", "-d", "--name", probe, "--network", "host", "--env-file", str(path),
                                  "--cap-drop", "ALL", "--security-opt", "no-new-privileges", candidate.image],
                        "candidate read-only schema probe could not start", timeout=180)
            finally:
                path.unlink(missing_ok=True)
            api = Api("http://127.0.0.1:%d" % SCHEMA_PROBE_PORT, self.api.credential, loopback=True)
            last_error = ""
            for _ in range(90):
                try:
                    view = self.schema_journal(api)
                    if view != self.journal:
                        raise SchemaMismatchError("candidate migration set differs from the actual baseline database")
                    self.journal["candidateImageDigest"] = candidate.image.rsplit("@", 1)[1]
                    return
                except SchemaMismatchError as exc:
                    raise ProofError(
                        f"candidate schema compatibility preflight refused before deployment mutation: {exc}"
                    ) from exc
                except ProofError as exc:
                    last_error = str(exc)
                    self.sleep(2)
            detail = f": {last_error}" if last_error else ""
            raise ProofError(f"candidate schema compatibility preflight refused before deployment mutation{detail}")
        finally:
            failures = []
            try:
                checked(self.run, ["docker", "rm", "-f", probe], "schema probe cleanup failed", timeout=60)
            except ProofError:
                failures.append("candidate-schema-probe")
            for group, identity in rules:
                try:
                    self.aws("ec2", "revoke-security-group-ingress", "--group-id", group, "--security-group-rule-ids", identity)
                except ProofError:
                    failures.append("candidate-schema-probe-admission")
            self.probe_cleanup_failures.extend(failures)
            require(not failures, "candidate schema preflight cleanup incomplete")

    def controller_credentials(self):
        approved_role = os.environ.get("HONUA_UPDATE_ROLLBACK_CONTROLLER_ROLE_ARN", "")
        require(approved_role.startswith("arn:aws:iam::") and ":role/" in approved_role,
                "operator-approved independent controller role ARN required")
        credentials = self.aws("sts", "assume-role", "--role-arn", approved_role,
            "--role-session-name", "honua-update-rollback-controller", "--duration-seconds", "3600")["Credentials"]
        return {"AWS_ACCESS_KEY_ID": credentials["AccessKeyId"], "AWS_SECRET_ACCESS_KEY": credentials["SecretAccessKey"],
                "AWS_SESSION_TOKEN": credentials["SessionToken"], "AWS_REGION": self.target.region}

    def startup_profile(self):
        """Run-local Production startup configuration shared by the probe, migrator and controller.

        Mints an encryption master key and an audit chain key. An optional operator supplement
        (--controller-env, e.g. telemetry or storage settings) is appended, but it may not set any
        reserved key: the store, target/release wiring and credentials belong to this producer.
        Returns the env lines.
        """
        if getattr(self, "_profile", None) is not None:
            return self._profile
        lines = ["ASPNETCORE_ENVIRONMENT=Production",
                 "Security__ConnectionEncryption__MasterKey=" + secrets.token_hex(32),
                 "AuditLog__ChainVerification__Key=" + secrets.token_hex(32)]
        if self.controller_env and Path(self.controller_env).is_file() and Path(self.controller_env).stat().st_size:
            supplement = Path(self.controller_env)
            require(not supplement.is_symlink() and supplement.stat().st_mode & 0o077 == 0,
                    "controller startup supplement must be a private regular file")
            extra = [line for line in supplement.read_text().splitlines() if "=" in line and not line.startswith("#")]
            require(not any(env_key(line).startswith(RESERVED_STARTUP_KEYS) for line in extra),
                    "controller startup supplement must not override the hermetic store, derived wiring or credentials")
            lines.extend(extra)
        self._profile = lines
        return self._profile

    def provision_controller_store(self):
        """Start a run-local PostGIS reserved for this run's retained controller."""
        suffix = hashlib.sha256((self.cell + str(os.getpid())).encode()).hexdigest()[:12]
        password = secrets.token_hex(24)
        pg = "honua-rollback-pg-" + suffix
        with tempfile.NamedTemporaryFile(mode="w", prefix="honua-store-", delete=False) as temporary:
            path = Path(temporary.name)
            path.chmod(0o600)
            temporary.write("POSTGRES_USER=honua\nPOSTGRES_DB=honua\nPOSTGRES_PASSWORD=" + password + "\n")
        try:
            self.store_containers.append(pg)
            checked(self.run, ["docker", "run", "-d", "--name", pg, "--env-file", str(path),
                               "-p", "127.0.0.1:%d:5432" % CONTROLLER_STORE_PORTS["postgis"], CONTROLLER_STORE_IMAGES["postgis"]],
                    "controller store database could not start", timeout=300)
        finally:
            path.unlink(missing_ok=True)
        probe = ["docker", "exec", pg, "pg_isready", "-h", "127.0.0.1", "-U", "honua", "-d", "honua"]
        for _ in range(60):
            try:
                checked(self.run, probe, "controller store database not ready", timeout=30)
                break
            except ProofError:
                self.sleep(2)
        else:
            raise ProofError("controller store database not ready")
        return {"ConnectionStrings__DefaultConnection": "Host=127.0.0.1;Port=%d;Database=honua;Username=honua;Password=%s"
                % (CONTROLLER_STORE_PORTS["postgis"], password)}

    def migrate_controller_store(self, prior, store):
        """Let image A itself migrate the fresh store, prove the set matches A, and mint the approver.

        A runs its normal startup (migrations enabled) on loopback with no deploy target or AWS
        identity. Its own bidirectional migration plan must then be empty both ways, so the store is
        exactly A's schema. The approver is a separate principal holding only admin:read +
        admin:approve, created through A's admin API in that store. The migrator is then removed.
        """
        lines = self.startup_profile()
        derived = {"ASPNETCORE_URLS": "http://127.0.0.1:%d" % STORE_MIGRATOR_PORT, "HONUA_ADMIN_PASSWORD": self.api.credential,
                   "Licensing__Mode": "Disabled", "HONUA_SKIP_MIGRATIONS": "false", **store}
        migrator = "honua-rollback-migrate-" + hashlib.sha256((self.cell + str(os.getpid())).encode()).hexdigest()[:12]
        with tempfile.NamedTemporaryFile(mode="w", prefix="honua-migrate-", delete=False) as temporary:
            path = Path(temporary.name)
            path.chmod(0o600)
            temporary.write("\n".join(lines + [k + "=" + str(v) for k, v in derived.items()]) + "\n")
        self.store_containers.append(migrator)
        try:
            checked(self.run, ["docker", "run", "-d", "--name", migrator, "--network", "host", "--env-file", str(path),
                               "--cap-drop", "ALL", "--security-opt", "no-new-privileges", prior.image],
                    "controller store migration (image A) could not start", timeout=180)
        finally:
            path.unlink(missing_ok=True)
        api = Api("http://127.0.0.1:%d" % STORE_MIGRATOR_PORT, self.api.credential, loopback=True)
        for _ in range(90):
            try:
                # The migrator has no deploy target, so only the migration half of the preflight
                # applies: A's own live plan must be empty in both directions.
                plan = api.get("/api/v1/admin/deploy/preflight?includeDiagnostics=true").get("migration", {})
                require(plan.get("planAvailable") is True and plan.get("upgradeRequired") is False
                        and plan.get("pendingScripts") == [] and plan.get("executedButNotDiscoveredScripts") == []
                        and not plan.get("planError"), "controller store migration set differs from image A")
                migration = {"method": "image-a-migrated-hermetic-store", "pendingScripts": 0, "extraScripts": 0}
                break
            except ProofError:
                self.sleep(2)
        else:
            raise ProofError("image A did not migrate the controller store to its own migration set")
        self.approval_key = self.mint_approver(api)
        checked(self.run, ["docker", "rm", "-f", migrator], "controller store migrator cleanup failed", timeout=60)
        self.store_containers.remove(migrator)
        return migration

    def mint_approver(self, api):
        status, response = api.request("POST", "/api/v1/admin/api-keys", {
            "name": "update-rollback-approver-" + secrets.token_hex(4), "permissions": list(APPROVER_PERMISSIONS)})
        require(status in (200, 201), "per-run approver principal could not be created")
        data = response.get("data", response)
        key = data.get("key") if isinstance(data, dict) else None
        require(isinstance(key, str) and key and not any(c in key for c in "\r\n") and key != self.api.credential,
                "per-run approver credential must be a distinct API key")
        identity = data.get("apiKey") if isinstance(data.get("apiKey"), dict) else {}
        granted = identity.get("permissions")
        # The creation response must echo the effective grants exactly: a missing list could hide a
        # default or broader grant, so absence refuses just like a wider set does.
        require(isinstance(granted, list) and all(isinstance(g, str) for g in granted)
                and sorted(granted) == sorted(APPROVER_PERMISSIONS),
                "per-run approver must hold exactly admin:read + admin:approve")
        return key

    def start_controller(self, prior, candidate):
        """Retain a separate server process/durable store for the entire switch and rollback.

        The store is hermetic: a run-local PostGIS that image A migrates itself, with a
        per-run approver principal minted in it. The controller then runs A with migrations
        disabled. Target identity/backend parameters come only from this restored IaC root. Only
        that controller assumes the explicitly approved role ARN. The runner keeps the provisioning identity for exact Terraform staging.
        """
        require(self.api.credential and not self.api.credential.startswith("Bearer "), "controller bootstrap requires the owned API key")
        store = self.provision_controller_store()
        self.store_migration = self.migrate_controller_store(prior, store)
        self.controller_store = {"topology": "hermetic-per-run", "images": dict(CONTROLLER_STORE_IMAGES),
                                 "migratedBy": prior.image, "migration": self.store_migration,
                                 "approverPermissions": list(APPROVER_PERMISSIONS)}
        lines = self.startup_profile()
        env = "\n".join(lines + [k + "=" + v for k, v in store.items()])
        target_id = self.output_value("control_plane_target_id")
        target_name = self.output_value("control_plane_target_name")
        backend = "honua-gitops-aws-lambda"
        parameters = {
            "aws.lambda.function_name": self.output_value("lambda_function_name"), "aws.lambda.alias_name": "live",
            "aws.region": self.target.region}
        derived = {"ASPNETCORE_URLS": "http://127.0.0.1:%d" % CONTROLLER_PORT, "HONUA_ADMIN_PASSWORD": self.api.credential,
            "Licensing__Mode": "Disabled", "HONUA_SKIP_MIGRATIONS": "true", "ControlPlane__DeployTargets__0__TargetId": target_id,
            "ControlPlane__DeployTargets__0__TargetKind": "AwsLambda",
            "ControlPlane__DeployTargets__0__Backend": backend, "ControlPlane__DeployTargets__0__TargetName": target_name,
            "ControlPlane__DeployTargets__0__Environment": "cert", "ControlPlane__DeployTargets__0__RequiresApproval": "true", "ControlPlane__PlatformRelease__Version":
                candidate.version,
            "ControlPlane__PlatformRelease__ServingArtifactReference": candidate.image_for(self.cell),
            "ControlPlane__PlatformRelease__Workers__0__RuntimeProfile": "managed",
            "ControlPlane__PlatformRelease__Workers__0__ArtifactReference": candidate.image}
        for key, value in parameters.items():
            derived["ControlPlane__DeployTargets__0__Parameters__" + key] = str(value)
        derived.update(self.controller_credentials())
        self.controller_name = "honua-rollback-" + hashlib.sha256((self.cell + str(os.getpid())).encode()).hexdigest()[:16]
        with tempfile.NamedTemporaryFile(mode="w", prefix="honua-controller-", delete=False) as temporary:
            path = Path(temporary.name)
            path.chmod(0o600)
            temporary.write(env.rstrip() + "\n" + "\n".join(key + "=" + str(value) for key, value in derived.items()) + "\n")
        try:
            checked(self.run, ["docker", "run", "-d", "--name", self.controller_name, "--network", "host",
                    "--env-file", str(path), "--cap-drop", "ALL", "--security-opt", "no-new-privileges", prior.image],
                    "retained controller startup failed", timeout=180)
        finally:
            path.unlink(missing_ok=True)
        controller = Api("http://127.0.0.1:%d" % CONTROLLER_PORT, self.api.credential, loopback=True)
        for _ in range(90):
            try:
                preflight = controller.get("/api/v1/admin/deploy/preflight")
                if preflight.get("readyForCoordinatedDeploy") is True:
                    break
            except ProofError:
                pass
            self.sleep(2)
        else:
            raise ProofError("independent controller did not become ready")
        approval = Api("http://127.0.0.1:%d" % CONTROLLER_PORT, self.approval_key, loopback=True)
        self.deploy = DeployApi(controller, target_id, backend, approval_api=approval, sleep=self.sleep)

    def incompatible_target(self):
        # Planning is read-only. A nonexistent target must fail without creating a deploy operation.
        api = self.deploy.api if self.deploy else self.api
        code, _ = api.request("POST", "/api/v1/admin/deploy/plan", {
            "targetId": "qualification-nonexistent-target", "desiredRevision": "invalid-schema-target"})
        require(code in (400, 404, 409), "incompatible deployment target was not refused by preflight")
        return {"status": "pass", "outcome": "refused-before-mutation", "httpStatus": code}

    def stage(self, candidate):
        self.candidate = candidate
        if self.cell == "aws-ecs/postgresql":
            return {}
        previous = self.output_value("control_plane_current_revision")
        require(str(previous).isdigit() and int(previous) > 0, "published baseline Lambda version missing")
        require(self.mirror_repository, "approved same-region ECR mirror repository required")
        require(candidate.lambda_mirrored, "Lambda cell requires a recorded Lambda mirror digest")
        image = self.mirror_repository + "@" + candidate.lambda_digest
        self.target.stage_lambda(image, str(previous), release=candidate)
        desired = self.output_value("control_plane_desired_revision")
        require(desired != previous, "staged revision did not change")
        return {"previous": previous, "desired": desired}

    def plan(self, revisions):
        if self.deploy:
            self.deploy.plan(revisions["previous"], revisions["desired"])

    def update(self, revisions):
        self.updated = True
        if self.deploy:
            return self.deploy.submit(revisions["previous"], revisions["desired"], self.controller_name + "-update")
        return self.target.update(self.candidate.image, release=self.candidate, capture_evidence=True)

    def rollback(self, revisions):
        if self.deploy:
            return self.deploy.rollback(revisions["previous"])
        return self.target.rollback(capture_evidence=True)

    def observe(self, release, phase):
        if self.cell.startswith("aws-serverless/"):
            function = self.output_value("lambda_function_name")
            alias = self.aws("lambda", "get-alias", "--function-name", function, "--name", "live")
            require(not alias.get("RoutingConfig", {}).get("AdditionalVersionWeights"), "Lambda alias still splits candidate traffic")
            result = self.aws("lambda", "get-function", "--function-name", function, "--qualifier", alias["FunctionVersion"])
            require(result.get("Code", {}).get("ResolvedImageUri", "").endswith("@" + release.lambda_digest),
                    "actual alias version does not run selected Lambda image")
            native = {"kind": "lambda-alias", "version": alias["FunctionVersion"], "imageDigest": release.lambda_digest}
        else:
            cluster, service = self.output_value("ecs_cluster_name"), self.output_value("ecs_service_name")
            arns = self.aws("ecs", "list-tasks", "--cluster", cluster, "--service-name", service, "--desired-status", "RUNNING")["taskArns"]
            require(bool(arns), "no actually running ECS tasks")
            result = self.aws("ecs", "describe-tasks", "--cluster", cluster, "--tasks", *arns)
            require(not result.get("failures") and len(result.get("tasks", [])) == len(arns), "incomplete native ECS task observation")
            server = release.manifest["components"]["honua-server"]
            architecture = {"x86_64": "amd64", "arm64": "arm64"}.get(server.get("awsEcsArchitecture"))
            require(architecture is not None, "declared ECS architecture missing")
            accepted = {server["digest"], server.get("platformDigests", {}).get(architecture)} - {None}
            for task in result["tasks"]:
                containers = [c for c in task.get("containers", []) if c.get("image", "").split("@", 1)[0] == release.image.split("@", 1)[0]]
                require(task.get("lastStatus") == "RUNNING" and len(containers) == 1
                        and containers[0].get("lastStatus") == "RUNNING" and containers[0].get("image") == release.image
                        and containers[0].get("imageDigest") in accepted,
                        "actual serving ECS image differs from selected build")
            native = {"kind": "ecs-native-routing", "taskCount": len(arns), "imageDigest": server["digest"]}
        metadata = self.api.get("/api/v1/capabilities/manifest")
        identity = metadata.get("server", {})
        source = identity.get("deploymentRevision")
        require(identity.get("deploymentRevisionSource") in ("commit-sha", "assembly-metadata")
                and source == release.source, "served application source revision mismatch")
        capabilities = self.api.get("/api/v1/admin/capabilities")
        capabilities = capabilities.get("data", capabilities)
        require(capabilities.get("contractVersions") == release.manifest["components"]["honua-server"].get("contractVersions"),
                "booted contract versions differ from the retained input manifest")
        require(str(capabilities.get("schemaVersions", {}).get("database")) == release.schema, "booted schema declaration differs from the retained build")
        layer_index = serving_layer_index(self.api, self.fixture.get("serviceId", "e2e"))
        features = self.api.get(serving_path(self.fixture, layer_index)).get("features")
        require(isinstance(features, list) and len(features) == 2, "authored serving fixture missing")
        prove_serving_features({"features": features}, self.fixture)
        require(self.schema_journal() == {k: v for k, v in self.journal.items() if k != "candidateImageDigest"}, "schema changed unexpectedly across image switch")
        return {"phase": phase, "observedAt": time.time(), "native": native, "sourceRevision": source,
                "schemaJournal": self.journal, "servingFixture": {k: v for k, v in self.fixture.items() if k != "expectedFeatures"}}

    def submit_job(self):
        status, result = self.api.request("POST", "/ogc/processes/processes/" + self.process_id + "/execution", self.workload)
        require(status == 201 and result.get("status") in ("accepted", "running"), "real durable centroid submission refused")
        self.submitted_job = result.get("jobID")
        return result

    def job(self, identity):
        return self.api.get("/api/v1/admin/jobs/" + urllib.parse.quote(identity, safe=""))

    def output(self, identity):
        document = self.api.get("/ogc/processes/jobs/" + urllib.parse.quote(identity, safe="") + "/results")
        outputs = document.get("outputs", document)
        require(isinstance(outputs, dict) and len(outputs) == 1, "GP result is missing or duplicated")
        artifact = next(iter(outputs.values()))
        feature = artifact.get("value")
        if feature is None:
            href = artifact.get("href", "")
            require(href.startswith("data:application/geo+json;base64,"), "centroid output is not the canonical bounded artifact")
            try:
                feature = json.loads(base64.b64decode(href.split(",", 1)[1], validate=True))
            except (ValueError, TypeError) as exc:
                raise ProofError("centroid artifact is invalid") from exc
        if self.expected_feature is not None:
            require(feature == self.expected_feature, "real GP output differs from the independently authored reviewed feature")
            oracle = "retained-reviewed-feature"
        else:
            geometry, properties = feature.get("geometry", {}), feature.get("properties", {})
            xy = geometry.get("coordinates")
            require(feature.get("type") == "Feature" and geometry.get("type") == "Point"
                    and isinstance(xy, list) and len(xy) == 2 and all(type(n) in (int, float) and math.isfinite(n) and abs(n) <= 1e-8 for n in xy)
                    and properties.get("processId") == "geometry.centroid" and properties.get("inputSrid") == 4326,
                    "centroid output differs from independently authored origin oracle")
            oracle = "symmetric-polygon-centroid-origin"
        return {"sha256": digest(json.dumps(feature, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()),
                "fixtureSha256": self.workload_binding,
                "oracle": oracle, "featureCount": 1}

    def execution_events(self, identity, started):
        # CloudWatch publication is asynchronous. Wait for independent events, then re-read
        # after a bounded settle interval; missing or duplicate events never become success.
        for _ in range(30):
            events = self._execution_events(identity, started)
            if events["started"] > 1 or events["completed"] > 1:
                return events
            if events["started"] == events["completed"] == 1:
                self.sleep(5)
                repeated = self._execution_events(identity, started)
                if repeated == events:
                    return events
                if repeated["started"] > 1 or repeated["completed"] > 1:
                    return repeated
            self.sleep(2)
        raise ProofError("independent execution events did not settle within the bounded publication window")

    def _execution_events(self, identity, started):
        # Query all streams in every declared worker log group, with AWS CLI automatic pagination.
        # Restrict to this exact job id, deduplicate provider event ids, never count status reads.
        job = self.job(identity)
        groups = set()
        provider = job.get("providerOperationId")
        if self.cell.startswith("aws-serverless/"):
            require(provider, "Batch execution provider identity missing")
            jobs = self.aws("batch", "describe-jobs", "--jobs", provider).get("jobs", [])
            require(len(jobs) == 1 and jobs[0].get("jobId") == provider and jobs[0].get("status") == "SUCCEEDED"
                    and len(jobs[0].get("attempts", [])) == 1, "Batch provider does not prove one successful attempt")
            actual = jobs[0]
            all_jobs = self.aws("batch", "list-jobs", "--job-queue", actual["jobQueue"], "--filters",
                json.dumps([{"name": "JOB_NAME", "values": [actual["jobName"]]}])).get("jobSummaryList", [])
            matching = [j["jobId"] for j in all_jobs if j.get("jobName") == actual["jobName"]]
            require(matching == [provider], "Batch job-name discovery found duplicate or missing executions")
            definitions = self.aws("batch", "describe-job-definitions", "--job-definitions", actual["jobDefinition"])["jobDefinitions"]
            require(len(definitions) == 1, "Batch execution definition is ambiguous")
            options = definitions[0].get("containerProperties", {}).get("logConfiguration", {}).get("options", {})
            groups.add(options.get("awslogs-group", "/aws/batch/job"))
        else:
            cluster = self.output_value("ecs_cluster_name")
            services = [self.output_value("ecs_service_name")]
            description = self.aws("ecs", "describe-services", "--cluster", cluster, "--services", *services)
            require(not description.get("failures") and len(description.get("services", [])) == len(services),
                    "complete ECS worker service set could not be observed")
            for service in description["services"]:
                # Include every active deployment, retaining the old worker stream through drain.
                revisions = {d["taskDefinition"] for d in service.get("deployments", [])} | {service["taskDefinition"]}
                for revision in revisions:
                    definition = self.aws("ecs", "describe-task-definition", "--task-definition", revision)["taskDefinition"]
                    for container in definition.get("containerDefinitions", []):
                        log = container.get("logConfiguration", {})
                        if container.get("essential") is True:
                            require(log.get("logDriver") == "awslogs" and log.get("options", {}).get("awslogs-group"),
                                    "every possible ECS job worker must have observable CloudWatch logs")
                            groups.add(log["options"]["awslogs-group"])
        require(bool(groups), "native worker log group coverage missing")
        from datetime import datetime
        start_ms = int(datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp() * 1000)
        started_events, completed_events = set(), set()
        for group in groups:
            result = self.aws("logs", "filter-log-events", "--log-group-name", group,
                              "--start-time", str(start_ms), "--filter-pattern", '"' + identity + '"')
            for event in result.get("events", []):
                message = event.get("message", "")
                if "Job execution started: " + identity + "," in message:
                    started_events.add(event["eventId"])
                if "Job execution completed: " + identity + ", Status=Succeeded" in message:
                    completed_events.add(event["eventId"])
        return {"started": len(started_events), "completed": len(completed_events),
                "eventIdsSha256": digest(json.dumps(sorted(started_events | completed_events)).encode())}

    def close(self):
        failures = list(self.probe_cleanup_failures)
        if self.submitted_job:
            try:
                row = self.job(self.submitted_job)
                if row.get("status") not in ("Succeeded", "Failed", "Cancelled"):
                    code, _ = self.api.request("DELETE", "/ogc/processes/jobs/" + urllib.parse.quote(self.submitted_job, safe=""))
                    require(code in (200, 202), "owned GP cleanup cancellation refused")
                    for _ in range(60):
                        if self.job(self.submitted_job).get("status") in ("Succeeded", "Failed", "Cancelled"):
                            break
                        self.sleep(2)
                    else:
                        raise ProofError("owned GP cancellation not confirmed")
            except Exception:
                failures.append("owned-inflight-job")
        if self.controller_name:
            try:
                checked(self.run, ["docker", "rm", "-f", self.controller_name], "retained controller cleanup failed", timeout=60)
            except Exception:
                failures.append("retained-controller")
        # The hermetic controller store never outlives the run.
        for container in reversed(getattr(self, "store_containers", [])):
            try:
                checked(self.run, ["docker", "rm", "-f", "-v", container], "controller store cleanup failed", timeout=60)
            except Exception:
                failures.append("controller-store")
        return failures


def fixture_binding(path):
    """Bind resolved publication IDs to the independent maintained seed SQL, never either response."""
    raw = Path(path).read_bytes()
    manifest = json.loads(raw)
    publication = manifest.get("slice1", {}).get("e2e_src_fs", {})
    layer = publication.get("layerId")
    require(publication.get("service") == "e2e" and type(layer) is int and layer >= 0
            and manifest.get("layers", {}).get("e2e_src_fs") == layer,
            "retained seed manifest does not bind the authored e2e publication")
    seed = SEED_SCRIPT.read_bytes()
    sql = seed.decode("utf-8").split("psql_apply <<'SQL'\n", 1)[1].split("\nSQL\n", 1)[0]
    match = re.search(r"INSERT INTO honua_data.e2e_src_fs \(name, geom\) VALUES\s*(.*?);", sql, re.S)
    require(match is not None and "gid   serial PRIMARY KEY" in sql and "DROP TABLE IF EXISTS honua_data.e2e_src_fs;" in sql,
            "maintained seed SQL no longer matches the reviewed serial Point fixture")
    values = match.group(1)
    row = re.compile(r"\('((?:[^']|'')*)',\s*ST_SetSRID\(ST_MakePoint\((-?[0-9.]+),\s*(-?[0-9.]+)\),4326\)\)")
    rows = list(row.finditer(values))
    require(len(rows) == 2 and not row.sub("", values).strip(" ,\r\n\t"),
            "maintained seed Point rows require a reviewed fixture update")
    expected = [{"id": str(index), "name": m[1].replace("''", "'"),
                 "geometry": {"type": "Point", "coordinates": [float(m[2]), float(m[3])]}}
                for index, m in enumerate(rows, 1)]
    return {"serviceId": "e2e", "layerId": layer, "seedManifestSha256": hashlib.sha256(raw).hexdigest(),
            "seedScriptSha256": hashlib.sha256(seed).hexdigest(), "seedSqlSha256": hashlib.sha256(sql.encode()).hexdigest(),
            "expectedFeaturesSha256": hashlib.sha256(json.dumps(expected, sort_keys=True, separators=(",", ":"),
                                                            allow_nan=False).encode()).hexdigest(),
            "expectedFeatures": expected}


def serving_layer_index(api, service="e2e"):
    listing = api.get(f"/rest/services/{service}/FeatureServer?f=json")
    layers = listing.get("layers")
    require(isinstance(layers, list) and len(layers) >= 1,
            "authored serving fixture FeatureServer listing has no layers")
    named = [entry for entry in layers if isinstance(entry, dict) and entry.get("name") in ("e2e_src_fs", service)]
    candidates = named if named else (layers if len(layers) == 1 else [])
    require(len(candidates) == 1 and isinstance(candidates[0], dict),
            "authored serving fixture FeatureServer layer ambiguous")
    layer_id = candidates[0].get("id")
    require(type(layer_id) is int and layer_id >= 0,
            "authored serving fixture FeatureServer layer index invalid")
    return layer_id


def serving_path(fixture, layer_index):
    query = urllib.parse.urlencode({"f": "geojson", "where": "1=1", "outFields": "*", "outSR": 4326, "returnGeometry": "true"})
    return f"/rest/services/{fixture.get('serviceId', 'e2e')}/FeatureServer/{layer_index}/query?{query}"


def prove_serving_features(document, fixture):
    features = document.get("features")
    require(isinstance(features, list) and len(features) == 2, "authored serving fixture missing")
    actual = sorted(({"id": str(f.get("id")), "name": f.get("properties", {}).get("name"), "geometry": f.get("geometry")}
                     for f in features), key=lambda f: f["id"])
    require(actual == fixture["expectedFeatures"], "served data differs from independent authored fixture")
