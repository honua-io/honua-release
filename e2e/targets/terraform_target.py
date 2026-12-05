"""Config-driven Terraform deploy target — the shared driver for the AWS cells whose app endpoint is a
direct terraform output (serverless: Lambda+API GW; ECS: Fargate+ALB).

Each cell applies one honua-iac example root with the candidate image and pinned topology,
reads the `honua_url` output, and (the caller runs the canonical set) then destroys — ephemeral,
run-scoped, reaper-on-teardown. BLOCKED (honest, not green) until terraform + AWS creds + a deployable
image + the honua-iac tree are all present.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import shutil
import secrets
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .base import Availability, DeployTarget, ProvisionError
from .managed_custody import CUSTODY_VAR, AwsManagedCustody, aws_transcript_signing_key

AWS_TEMPORARY_CREDENTIALS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

# The release-cell reaper contract (honua-iac bootstrap/aws-release-cells "Caller migration"): the
# honua-release-cell-reaper role may delete only resources tagged Owner=release-cell with a
# ValidationRunId, and sweep-orphaned-validation-infra.sh --owner-tag release-cell reaps only those
# whose `gha-<run id>-` names a completed run of this repository. The values are fixed for the life
# of a run, so re-applies (update/rollback transitions, teardown) never see a tag diff.
RELEASE_CELL_OWNER = "release-cell"


def reaper_tags(run_id, target: str, redis_enabled: bool) -> dict:
    stack = target.removeprefix("aws-") + "-redis-" + ("on" if redis_enabled else "off")
    return {"Owner": RELEASE_CELL_OWNER, "ValidationRunId": f"gha-{run_id}-aws-{stack}"}


@dataclass(frozen=True)
class TfTargetSpec:
    name: str
    root: str            # path under the honua-iac tree, e.g. infrastructure/terraform/examples/aws
    image_env: str       # env var holding the deployable image (differs: ECR Lambda image vs ECS image)
    image_var: str       # the terraform variable that takes the image (honua_image_uri vs honua_image)
    endpoint_output: str = "honua_url"
    redis_var: str = "redis_enabled"
    image_hint: str = ""  # human hint for the BLOCKED message
    # Extra terraform vars this root needs for an EPHEMERAL, reaped-on-teardown cert run. The ECS root's
    # ALB defaults enable_deletion_protection=true, which strands the ALB on `terraform destroy` (an
    # orphaned ALB every run) for the ecs cell. Force it off here (the shell integration harness already
    # does the same via TF_VAR_alb_deletion_protection=false). Serverless has no ALB, so it stays empty
    # there — the serverless root doesn't declare the var, and passing it would be a terraform error.
    ephemeral_vars: tuple[str, ...] = ()
    # `name=value` vars passed ONLY when the pinned root declares `name` (Terraform rejects an
    # undeclared -var), so one spec works across iac pins that added the input later. honua-iac
    # v0.2.0's examples/aws flipped two defaults that an ephemeral cell cannot live with:
    #   * rds_deletion_protection defaults true, so `terraform destroy` cannot delete the RDS
    #     instance and strands it with the VPC (e2e-cloud-aws run 36560629698);
    #   * enable_postgis defaults false (private-RDS production shape), so the server's PostGIS
    #     preflight exits at startup and the ALB answers 503. The cell's RDS is publicly accessible
    #     to the runner's /32 (needs_runner_db_access), which is exactly the reachability the
    #     local-exec PostGIS bootstrap requires, as on v0.1.0 where it defaulted true.
    declared_ephemeral_vars: tuple[str, ...] = ()
    # `name=value` vars like declared_ephemeral_vars, passed on Redis-on cells only and only when the
    # pinned root declares `name`: the S10 large-import background window (honua-release#548).
    redis_on_declared_vars: tuple[str, ...] = ()
    needs_runner_db_access: bool = False
    # honua-release#128 — the ECS cell's ALB security group.
    #
    # The aws-ecs module's ALB is internet-facing (`internal = false`, public subnets) so its DNS name
    # resolves from anywhere, but its SECURITY GROUP is not: with allow_http_ingress_cidrs and
    # allow_https_ingress_cidrs both unset and no certificate configured, the module falls back to
    #     http_ingress_cidrs = [vpc_cidr_block]
    # (modules/aws-ecs/main.tf locals; its README says so out loud: "the ALB listener defaults to
    # VPC-only ingress using the active VPC CIDR"). The GitHub-hosted runner is not in that VPC, so
    # every SYN to the ALB was dropped and every probe timed out — which is the whole of #128.
    #
    # The runner's own /32 is the correct opening: it is the same ephemeral address the PostGIS
    # bootstrap already opens RDS to, and the same one the EKS cell publishes its API server and load
    # balancer to. It admits exactly the caller doing the certifying and nothing else, so the cell gets
    # a reachable endpoint without ever putting a plain-HTTP ALB on 0.0.0.0/0 (which the module's own
    # `http_ingress_requires_https` check exists to discourage).
    needs_runner_alb_access: bool = False
    architecture_env: str = ""
    architecture_var: str = ""
    architecture_is_list: bool = False
    # (ENV_NAME, terraform_var) pairs. The env value is passed as `-var=terraform_var=<value>` when
    # the pinned root declares terraform_var; a declaring root with the env unset is BLOCKED rather
    # than applied with the module's fallback (the Lambda+Batch cell must run the pinned Batch image).
    env_vars: tuple[tuple[str, str], ...] = ()
    # (ENV_NAME, terraform_var) pairs for redis-on cells only, passed when the env is set and the
    # pinned root declares terraform_var. A var named in redis_required_vars that the root declares
    # but whose env is unset refuses provisioning with the owner step, rather than letting the plan
    # refuse later with a module error; destroy never refuses (a cell that could not plan built nothing).
    redis_env_vars: tuple[tuple[str, str], ...] = ()
    redis_required_vars: tuple[str, ...] = ()
    # (ENV_NAME, terraform_var) pairs for recommended inputs: passed when the env is set and the
    # pinned root declares terraform_var, on every cell. Unlike env_vars, an unset env never blocks or
    # refuses; the root plans with its own default (and its own warning).
    optional_env_vars: tuple[tuple[str, str], ...] = ()
    # Optional vars withheld from Redis-on cells only (the cell keeps them on Redis-off): a Lambda
    # function environment is capped at 4 KB and the Redis-on serverless cell is over it once the
    # key ring, GP Batch and the audit-key reference are all present (run 38046060497, 4118 bytes).
    redis_on_withholds_optional_env_vars: bool = False
    # Opt-in vars: passed only when `opt_in_env` is "true". A root that does not declare one of them
    # is a provisioning failure, not a silent drop: the caller asked for that capability.
    opt_in_env: str = ""
    opt_in_vars: tuple[str, ...] = ()
    # Redis-on only: the env var naming an operator-owned S3 bucket for shared file storage. When
    # it is set and the pinned root declares every input in REDIS_ON_SCALE_INPUTS, the Redis-on
    # cell runs REDIS_ON_TASKS tasks in the MultiNode topology (see the constants below).
    redis_on_scale_bucket_env: str = ""
    # Redis-on only, for roots that do not scale through REDIS_ON_SCALE_INPUTS (the Lambda cell):
    # the file-storage inputs (provider, bucket, key prefix) that make the API host and the GP Batch
    # workers share one S3 bucket, which a background import accepted by the Lambda needs to run on
    # Batch (honua-server#5916, honua-iac#243). Passed only when the pinned root declares every one;
    # the region input is left to the module (it renders its own region). A declaring root with
    # file_storage_bucket_env unset refuses the Redis-on cell (S10 would otherwise record the typed
    # 503 instead of the background import); destroy never refuses.
    file_storage_inputs: tuple[str, ...] = ()
    file_storage_bucket_env: str = ""
    # Run the generic server image on the runner against the cell's database before the cell is
    # probed. The serverless root keeps skip_migrations=true (a Lambda cold start must not race a
    # schema migration), so without this step the Lambda serves an unmigrated database.
    migrate_image_env: str = ""
    # honua-server#6750: on a migrating root that declares SERVING_CLOSED_VAR, the first apply holds
    # the cell closed (reserved concurrency 0 on the API and control-plane event Lambdas), migrate()
    # runs, and only then a second apply opens it. See TerraformTarget.provision/open_serving.
    # honua-release#450: give the cell a per-run HTTPS hostname under the account's public hosted
    # zone (domain_name + route53_zone_id: the module issues an ACM certificate, validates it in that
    # zone and aliases the name to the ALB, or to the API Gateway regional custom domain on the
    # serverless root), so the pinned honua CLI/MCP proxy accept the endpoint (HTTPS-only for
    # credentials) and the reviewed demo CSP admits it (https://*.honua.io). Only when both
    # CELL_DNS_ZONE_ENV and CELL_DNS_PARENT_ENV are set; otherwise the cell keeps its default
    # endpoint (the plain-HTTP ALB, or the execute-api URL), unchanged.
    cell_domain: bool = False
    # The root inputs the domain path sets. A root that lacks any of them refuses provisioning when
    # the DNS variables are set, unless cell_domain_optional_on_root: then an older iac pin whose
    # root predates the inputs simply keeps its default endpoint (the serverless root gained them in
    # honua-iac#232, after the release account's DNS variables were already set).
    cell_domain_inputs: tuple[str, ...] = ("domain_name", "route53_zone_id", "allow_https_ingress_cidrs")
    cell_domain_optional_on_root: bool = False
    # The HTTPS cell serves an ALB redirect-only listener on port 80 (owner decision 8 of 2026-10-10).
    # Load-balancer cells only: the serverless root has no ALB and no alb_enable_http_redirect.
    alb_http_redirect: bool = False
    # Browser origins the cell must answer CORS for, passed as cors_allowed_origins when the pinned
    # root declares it (honua-iac fix unit C4 renders them as Cors__AllowedOrigins__<n>).
    cors_allowed_origins: tuple[str, ...] = ()


# The Redis-on ECS cell runs two tasks (honua-release#377 stage 6). The journey's cross-replica
# read (6.replica-map) re-reads the saved map through the cell endpoint and needs two distinct
# Honua-Instance ids (honua-server#5790); on one task, run 38110106995 recorded "topology served one
# instance (8 re-reads agreeing)". honua-iac's aws-ecs module allows more than one task only in the
# MultiNode topology: deployment_mode=MultiNode, Redis, and AwsS3 file storage in an existing bucket
# (modules/aws-ecs main.tf preconditions). The bucket is operator-owned (HONUA_AWS_CELL_FILE_STORAGE_
# BUCKET, owner step in e2e/README.md); each cell writes under its own name-prefix key prefix.
# Redis-off stays one task: it is the serving-only topology, and MultiNode requires Redis.
REDIS_ON_TASKS = 2
REDIS_ON_SCALE_INPUTS = ("desired_count", "max_capacity", "deployment_mode", "file_storage_provider",
                         "file_storage_aws_s3_bucket_name", "file_storage_aws_s3_key_prefix")
# Every cell's server objects live under `release-cells/<name prefix>` in the operator-owned bucket;
# the module scopes the cell roles' object grants to `<prefix>/*` (honua-iac#243). The S10 fixture the
# harness stages sits beside it under `release-cells/<cell>/s10/` (large_import.object_key): the server
# never reads it with its own role, only through the harness-minted presigned URL, and both sit under
# the bucket's one-day `release-cells/` lifecycle backstop (CELL_FILE_STORAGE_ROOT).
CELL_FILE_STORAGE_ROOT = "release-cells/"
FILE_STORAGE_INPUTS = ("file_storage_provider", "file_storage_aws_s3_bucket_name", "file_storage_aws_s3_key_prefix")
FILE_STORAGE_KEY_PREFIX_VAR = "file_storage_aws_s3_key_prefix"


def cell_file_storage_prefix(name_prefix: str) -> str:
    """The FileStorage key prefix a cell passes: `release-cells/<name prefix>`."""
    return CELL_FILE_STORAGE_ROOT + name_prefix


_S3_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")

# Repository variables (not secrets) naming the public hosted zone that carries per-run cell names.
CELL_DNS_ZONE_ENV = "HONUA_AWS_CELL_DNS_ZONE_ID"
CELL_DNS_PARENT_ENV = "HONUA_AWS_CELL_DNS_PARENT"
# Cell names live one level below the parent (`<label>.cert.<parent>`), apart from anything else the
# zone serves, so the teardown check can tell the harness's records from the rest of the zone.
CELL_DNS_SUBDOMAIN = "cert"
# The demo pages are served from this loopback origin by e2e/drivers/demos/run.sh (E2E_SITE_PORT).
DEMO_SITE_ORIGIN = "http://127.0.0.1:18099"
# ACM limits the certificate's first domain name to 64 octets; one DNS label is at most 63.
_ACM_DOMAIN_MAX = 64
_DNS_LABEL_MAX = 63
_ZONE_ID = re.compile(r"^Z[A-Z0-9]{1,31}$")
# honua-server#6750 (run 40746787170): an internet scanner called the Lambda cell's API Gateway URL
# before the pre-serving migration finished; the cold-started API instance logged
# DatabaseSchemaFloorException and answered every readiness probe 503 schema-floor until the cell
# was torn down. honua-iac's serverless root (v0.4.2+) declares serving_closed: reserved concurrency
# 0 on the API and control-plane event functions, so nothing can start an instance. A migrating
# target applies closed, migrates, then applies open. An older pin that does not declare it applies
# once, open, exactly as before.
SERVING_CLOSED_VAR = "serving_closed"
# Historical AWS roots bind a versioned seed secret to match the pinned legacy canary manifest.
# Managed roots use this Terraform input for a retained KMS key.
TRANSCRIPT_SIGNING_VAR = "transcript_signing"
TRANSCRIPT_SIGNING_KEY_ID = "terminal-model-canary"

_DNS_NAME = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class TerraformTarget(DeployTarget):

    def __init__(self, spec: TfTargetSpec, *, run_id: str = "local", region: str | None = None) -> None:
        self.spec = spec
        self.name = spec.name
        self.admission = "alb" if spec.needs_runner_alb_access else "none"
        self.run_id = run_id
        self.region = region or os.environ.get("AWS_REGION", "us-east-1")
        self._workdir: Path | None = None
        self._last_vars: list[str] = []
        # True between a closed provision apply and the opening apply (open_serving).
        self._serving_closed = False

    @property
    def admin_api_key(self) -> str:
        # Never derived: the Actions run id is public, so a password computed from it is a published
        # credential for a public endpoint. The provision phase mints one per cell.
        value = os.environ.get("HONUA_ADMIN_PASSWORD", "")
        if not value:
            raise ProvisionError(f"{self.name}: HONUA_ADMIN_PASSWORD is unset; refusing to derive an "
                                 "admin password from the public run id")
        return value

    @property
    def migrates_before_serving(self) -> bool:
        return bool(self.spec.migrate_image_env)

    def _closes_until_migrated(self) -> bool:
        """Provision closed only when a migration follows and the pinned root can hold the cell
        closed; an older root without the input keeps the single open apply."""
        return self.migrates_before_serving and self._root_declares(SERVING_CLOSED_VAR)

    def _iac_root(self) -> Path | None:
        base = os.environ.get("HONUA_IAC_DIR")
        if not base:
            return None
        root = Path(base) / self.spec.root
        return root if root.is_dir() else None

    def disclosed_deviations(self) -> list[dict]:
        """Operator settings this cell applied that differ from the product default (recorded in receipts)."""
        if any(v == f"-var={LAYER_PUBLISH_TIMEOUT_VAR}" for v in getattr(self, "_last_vars", []) or []):
            return [dict(LAYER_PUBLISH_TIMEOUT_DEVIATION)]
        return []

    def _root_declares(self, variable: str) -> bool:
        """True when the pinned honua-iac root declares `variable`. Passing an undeclared -var is a
        hard terraform error, and the example roots set module-only inputs (such as additional_env)
        internally rather than exposing them."""
        root = self._iac_root()
        if root is None:
            return False
        # Anchored like AwsEksTarget._root_declares: a comment that merely mentions the variable
        # must not count as a declaration.
        pattern = re.compile(r'^\s*variable\s+"' + re.escape(variable) + r'"\s*\{', re.MULTILINE)
        for tf_file in sorted(root.glob("*.tf")):
            try:
                body = tf_file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if pattern.search(body):
                return True
        return False

    def validate_topology(self, redis_enabled: bool) -> bool:
        """Return whether the root uses managed custody and reject retired topology inputs."""
        managed = self._root_declares(CUSTODY_VAR)
        if managed and redis_enabled:
            raise ProvisionError(f"{self.name}: Redis is retired for managed custody; use the PostgreSQL topology")
        return managed

    def _licensing_vars(self) -> list[str]:
        # 2026.1 ships licensing disabled (honua-release#338). Roots that expose licensing_mode get it
        # explicitly; older roots with no licensing input get nothing. Either way the cell's runtime
        # licensing assertion (GET /api/v1/admin/license reports disabled) decides pass or fail.
        return ["-var=licensing_mode=Disabled"] if self._root_declares("licensing_mode") else []

    @staticmethod
    def _has_aws_creds() -> bool:
        return bool(os.environ.get("AWS_ACCESS_KEY_ID") or os.environ.get("AWS_ROLE_ARN")
                    or os.environ.get("AWS_PROFILE") or os.environ.get("AWS_WEB_IDENTITY_TOKEN_FILE"))

    def availability(self) -> Availability:
        missing: list[str] = []
        if not shutil.which("terraform"):
            missing.append("terraform CLI")
        if not self._has_aws_creds():
            missing.append("AWS credentials (OIDC role / AWS_* env)")
        if not os.environ.get(self.spec.image_env):
            missing.append(f"{self.spec.image_env} ({self.spec.image_hint or 'deployable image'})")
        if self._iac_root() is None:
            missing.append("HONUA_IAC_DIR pointing at the honua-iac terraform tree")
        if self.spec.needs_runner_db_access and not os.environ.get("HONUA_AWS_DB_INGRESS_CIDR"):
            missing.append("HONUA_AWS_DB_INGRESS_CIDR (ephemeral runner /32 for PostGIS bootstrap)")
        if self.spec.needs_runner_alb_access and not os.environ.get("HONUA_AWS_RUNNER_CIDR"):
            missing.append("HONUA_AWS_RUNNER_CIDR (ephemeral runner /32 for ALB ingress)")
        if self.spec.architecture_env and not os.environ.get(self.spec.architecture_env):
            missing.append(f"{self.spec.architecture_env} (manifest-pinned runtime architecture)")
        for env_name, variable in self.spec.env_vars:
            if not os.environ.get(env_name) and self._root_declares(variable):
                missing.append(f"{env_name} (pinned value for terraform var {variable})")
        if self.spec.migrate_image_env and not os.environ.get(self.spec.migrate_image_env):
            missing.append(f"{self.spec.migrate_image_env} (generic server image for the pre-serving migration)")
        if self.spec.migrate_image_env and not shutil.which("docker"):
            missing.append("docker CLI (pre-serving migration)")
        missing.extend(self._managed_custody_requirements())
        if missing:
            return Availability(False, f"{self.name} not runnable: " + "; ".join(missing), missing)
        return Availability(True, f"{self.name} prerequisites present")

    def _managed_custody_requirements(self) -> list[str]:
        if not self._root_declares(CUSTODY_VAR):
            return []
        missing = []
        try:
            AwsManagedCustody.from_environment()
        except ProvisionError as error:
            missing.append(str(error))
        if self.spec.migrate_image_env and not all(os.environ.get(key) for key in AWS_TEMPORARY_CREDENTIALS):
            missing.append("temporary AWS session for the managed pre-serving migration")
        return missing

    def _tf(self, root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["terraform", f"-chdir={root}", *args], text=True, capture_output=True, check=check)

    def name_prefix(self, redis_enabled: bool) -> str:
        """The cell's name_prefix; it also opens the release-cell honuar*/honuan* namespaces."""
        redis_tag = "r" if redis_enabled else "n"
        return f"honua{redis_tag}{self.name.replace('-', '')[:5]}{self.run_id[:6]}".lower()[:18]

    def _historical_redis_environment(self) -> dict[str, str]:
        return {variable: env_name for env_name, variable in self.spec.redis_env_vars
                if self._root_declares(variable)}

    def _require_historical_redis_inputs(self, variables: dict[str, str]) -> None:
        unset = [env_name for variable, env_name in variables.items()
                 if variable in self.spec.redis_required_vars and not os.environ.get(env_name, "").strip()]
        if unset:
            raise ProvisionError(
                f"{self.name}: the pinned root requires {', '.join(unset)} on a Redis-on cell (an "
                "operator-owned Secrets Manager secret holding the operation key-ring certificate; "
                "owner step in e2e/README.md)")

    def _historical_custody_vars(self, variables: dict[str, str]) -> list[str]:
        values = [f"-var={variable}={os.environ[env_name].strip()}" for variable, env_name in variables.items()
                  if os.environ.get(env_name, "").strip()]
        if self.name == "aws-ecs" and self._root_declares("honua_connection_encryption_master_key"):
            path = self._resolve_var_file("e2e/terraform/aws-ecs-historical-fresh-deployment.tfvars.json")
            values.append(f"-var-file={path}")
        return values

    def _vars(self, redis_enabled: bool, *, destroy: bool = False) -> list[str]:
        managed = self.validate_topology(redis_enabled)
        # The historical Redis mode MUST be part of the prefix. The cert harness runs the redis-on and redis-off
        # cells for the same target with the SAME run_id (one GITHUB_RUN_ID across the whole matrix) IN
        # PARALLEL against one AWS account; an identical name_prefix collides on named resources (RDS
        # identifier, Lambda name, ...) and fails the redis-on cell spuriously (DBInstanceAlreadyExists
        # / ResourceExistsException). The `r`/`n` (redis / no-redis) tag, placed right after the "honua"
        # prefix so it survives the length cap, keeps the two cells' resource sets independent. Bounded
        # to 18 chars to stay well inside RDS(63)/Lambda(64) identifier budgets once the module suffixes.
        prefix = self.name_prefix(redis_enabled)
        # honua-iac requires at least 32 characters plus mixed-case, digit and special characters.
        # The teardown job is a fresh runner without the provision job's password; destroy evaluates
        # but never applies the value, so a throwaway one satisfies the input contract there.
        if destroy and not os.environ.get("HONUA_ADMIN_PASSWORD"):
            admin_pw = f"Honua-Destroy-Aa1!{secrets.token_urlsafe(32)}"
        else:
            admin_pw = self.admin_api_key
        values = [
            "-input=false", "-no-color",
            f"-var=region={self.region}",
            f"-var=name_prefix={prefix}",
            *self._tag_vars(redis_enabled),
            "-var=environment=it",
            f"-var={self.spec.image_var}={os.environ[self.spec.image_env]}",
            f"-var=honua_admin_password={admin_pw}",
            *self._licensing_vars(),
            *(f"-var={v}" for v in self.spec.ephemeral_vars),
            *(f"-var={v}" for v in self.spec.declared_ephemeral_vars
              if self._root_declares(v.split("=", 1)[0])),
            *(f"-var={variable}={os.environ[env_name]}" for env_name, variable in self.spec.env_vars
              if os.environ.get(env_name) and self._root_declares(variable)),
            *(f"-var={variable}={os.environ[env_name].strip()}" for env_name, variable in self.spec.optional_env_vars
              if os.environ.get(env_name, "").strip() and self._root_declares(variable)
              and not (redis_enabled and self.spec.redis_on_withholds_optional_env_vars)),
        ]
        if managed:
            values.append(AwsManagedCustody.from_environment().terraform_arg())
        else:
            values.append(f"-var={self.spec.redis_var}={str(redis_enabled).lower()}")
            variables = self._historical_redis_environment() if redis_enabled else {}
            if not destroy:
                self._require_historical_redis_inputs(variables)
            values.extend(self._historical_custody_vars(variables))
        if self.spec.opt_in_env and os.environ.get(self.spec.opt_in_env, "").strip().lower() == "true":
            undeclared = [v.split("=", 1)[0] for v in self.spec.opt_in_vars
                          if not self._root_declares(v.split("=", 1)[0])]
            if undeclared:
                raise ProvisionError(f"{self.name}: {self.spec.opt_in_env}=true but the pinned root does "
                                     f"not declare {', '.join(undeclared)}")
            values.extend(f"-var={v}" for v in self.spec.opt_in_vars)
            model = os.environ.get(BEDROCK_MODEL_ENV, "").strip()
            if model:
                if not BEDROCK_MODEL.fullmatch(model):
                    raise ProvisionError(f"{self.name}: {BEDROCK_MODEL_ENV} must be an exact Claude or OpenAI GPT "
                                         f"Bedrock model id or us. profile, got {model!r}")
                if not self._root_declares("bedrock_ai_model"):
                    raise ProvisionError(f"{self.name}: {BEDROCK_MODEL_ENV} is set but the pinned root does not "
                                         "declare bedrock_ai_model")
                values.append(f"-var=bedrock_ai_model={model}")
            # The genuine-model canary's turn carries the bounded tool view plus signed provenance; the
            # local canary stack raises the proxy limits the same way (build-compose.yml). Passed only when
            # the pinned root declares the input (honua-iac studio_ai_proxy_limits), else server defaults.
            if self._root_declares("studio_ai_proxy_limits"):
                values.append("-var=studio_ai_proxy_limits=" + STUDIO_AI_PROXY_LIMITS)
        if (redis_enabled and self.name == "aws-serverless" and getattr(self, "transition_release", None) is not None):
            if not self._root_declares("gp_batch_retain_prior_definitions") and not destroy:
                raise ProvisionError("update/rollback requires a root with explicit prior Batch revision retention")
            if self._root_declares("gp_batch_retain_prior_definitions"):
                values.append("-var=gp_batch_retain_prior_definitions=true")
        if redis_enabled:
            values.extend(self._redis_on_scale_vars(prefix))
            values.extend(self._file_storage_vars(prefix, destroy=destroy))
            values.extend(f"-var={v}" for v in self.spec.redis_on_declared_vars
                          if self._root_declares(v.split("=", 1)[0]))
        if self.spec.needs_runner_db_access:
            raw_cidr = self._runner_cidr("HONUA_AWS_DB_INGRESS_CIDR")
            values.extend([
                "-var=db_publicly_accessible=true",
                f"-var=db_additional_ingress_cidrs={json.dumps([raw_cidr], separators=(',', ':'))}",
            ])
        domain = self._domain_vars(redis_enabled, destroy=destroy)
        values.extend(domain)
        if self.spec.needs_runner_alb_access:
            raw_cidr = self._runner_cidr("HONUA_AWS_RUNNER_CIDR")
            # With a certificate the runner is admitted to the HTTPS listener; plain-HTTP ingress is
            # not requested. The module serves a redirect-only listener on 80 to the same /32
            # (alb_enable_http_redirect, passed by _domain_vars when the root declares it).
            ingress = "allow_https_ingress_cidrs" if domain else "allow_http_ingress_cidrs"
            values.append(f"-var={ingress}={json.dumps([raw_cidr], separators=(',', ':'))}")
        if self.spec.cors_allowed_origins and self._root_declares("cors_allowed_origins"):
            values.append("-var=cors_allowed_origins="
                          + json.dumps(list(self.spec.cors_allowed_origins), separators=(",", ":")))
        if self.spec.architecture_env:
            architecture = os.environ.get(self.spec.architecture_env, "").strip()
            if architecture not in {"arm64", "x86_64"}:
                raise ProvisionError(
                    f"{self.name}: {self.spec.architecture_env} must be arm64 or x86_64, got {architecture!r}"
                )
            if not self.spec.architecture_var:
                raise ProvisionError(f"{self.name}: architecture_env requires architecture_var")
            architecture_value = (
                json.dumps([architecture], separators=(",", ":"))
                if self.spec.architecture_is_list
                else architecture.upper()
            )
            values.append(f"-var={self.spec.architecture_var}={architecture_value}")
        fixture_secret = getattr(self, "journey_signing_secret", None)
        if fixture_secret is not None and not destroy:
            if not self._root_declares("oidc_static_jwt"):
                raise ProvisionError("pinned root does not declare the typed cloud tenant issuer")
            values.append("-var=oidc_static_jwt=" + json.dumps({
                "issuer": "https://terminal-journey.invalid", "audience": "terminal-journey",
                "signing_key_secret_arn": fixture_secret["arn"],
                "signing_key_secret_version_id": fixture_secret["versionId"]}, separators=(",", ":")))
        values.extend(self._transcript_signing_vars(managed, destroy=destroy))
        release = getattr(self, "transition_release", None)
        if release is not None and not destroy:
            if not self._root_declares("platform_release"):
                raise ProvisionError("transition baseline requires the maintained typed platform_release input")
            serving = os.environ.get(self.spec.image_env, "")
            values.append("-var=platform_release=" + json.dumps({"version": release.version,
                "serving_artifact_reference": serving,
                "workers": [{"runtime_profile": "managed", "artifact_reference": release.image}]}, separators=(",", ":")))
        return values

    def _transcript_signing_vars(self, managed: bool, *, destroy: bool) -> list[str]:
        signer = getattr(self, "transcript_signing_secret", None)
        if managed:
            if signer is not None and not destroy:
                raise ProvisionError("managed custody requires a retained KMS transcript signer")
            binding = aws_transcript_signing_key()
        elif signer is not None and not destroy:
            # Historical canary roots receive the identifier of a versioned seed secret.
            binding = {"key_id": TRANSCRIPT_SIGNING_KEY_ID, "secret_arn": signer["arn"],
                       "version_id": signer["versionId"]}
        else:
            binding = None
        if binding is None:
            return []
        if not self._root_declares(TRANSCRIPT_SIGNING_VAR):
            raise ProvisionError(f"pinned root does not declare {TRANSCRIPT_SIGNING_VAR}")
        return [f"-var={TRANSCRIPT_SIGNING_VAR}=" + json.dumps(binding, separators=(",", ":"))]

    def _tag_vars(self, redis_enabled: bool) -> list[str]:
        # Owner decision 9: every cell resource carries the run id (and cell, and the run's ceiling)
        # so Cost Explorer can attribute its spend to the run. Passed only when the root declares it.
        if not self._root_declares("tags"):
            return []
        from cost_meter import run_tags
        tags = run_tags(self.run_id, f"{self.name}/redis-{'on' if redis_enabled else 'off'}",
                        os.environ.get("HONUA_CLOUD_COST_CEILING_USD"))
        tags.update(reaper_tags(self.run_id, self.name, redis_enabled))
        return [f"-var=tags={json.dumps(tags, separators=(',', ':'))}"]

    def _redis_on_scale_vars(self, name_prefix: str) -> list[str]:
        """The MultiNode inputs that run the Redis-on cell on REDIS_ON_TASKS tasks, or [].

        Passed only with an operator-owned bucket and a root that declares every input; anything
        else keeps the single-task topology (the replica check then stays blocked on it) rather
        than refusing the cell.
        """
        env = self.spec.redis_on_scale_bucket_env
        bucket = os.environ.get(env, "").strip() if env else ""
        if not bucket or not all(self._root_declares(v) for v in REDIS_ON_SCALE_INPUTS):
            return []
        return [f"-var=desired_count={REDIS_ON_TASKS}", f"-var=max_capacity={REDIS_ON_TASKS}",
                "-var=deployment_mode=MultiNode", *self._shared_file_storage(env, bucket, name_prefix)]

    def _file_storage_vars(self, name_prefix: str, *, destroy: bool = False) -> list[str]:
        """The shared-file-storage inputs of a Redis-on cell that does not scale (the Lambda cell), or [].

        Nothing on a root that lacks any of spec.file_storage_inputs (an older iac pin keeps the
        module's Local storage). A declaring root with the bucket variable unset refuses provisioning:
        without shared storage the Lambda refuses S10's background import with the typed 503.
        """
        inputs, env = self.spec.file_storage_inputs, self.spec.file_storage_bucket_env
        if not inputs or not env or not all(self._root_declares(v) for v in inputs):
            return []
        bucket = os.environ.get(env, "").strip()
        if not bucket:
            if destroy:
                return []
            raise ProvisionError(
                f"{self.name}: the pinned root declares shared file storage ({', '.join(inputs)}) but {env} is "
                "unset; the Redis-on cell needs the operator-owned bucket so S10's background import can run "
                "on AWS Batch (honua-release#548, owner step in e2e/README.md)")
        return self._shared_file_storage(env, bucket, name_prefix)

    def _shared_file_storage(self, env: str, bucket: str, name_prefix: str) -> list[str]:
        if not _S3_BUCKET.fullmatch(bucket):
            raise ProvisionError(f"{self.name}: {env} is not an S3 bucket name")
        return ["-var=file_storage_provider=AwsS3", f"-var=file_storage_aws_s3_bucket_name={bucket}",
                f"-var={FILE_STORAGE_KEY_PREFIX_VAR}={cell_file_storage_prefix(name_prefix)}"]

    def cell_domain_label(self, redis_enabled: bool) -> str:
        """The DNS label naming this cell in this run: `<run id>-<target>-redis-<on|off>`.

        Unique per run (the full Actions run id, never truncated) and per cell (target and Redis
        mode), so concurrent cells and concurrent runs never share a certificate or alias record.
        Deterministic, so the teardown job (a fresh runner) recomputes the name the apply used.
        Lowercase LDH, at most 63 octets and short enough that `<label>.cert.<parent>` fits ACM's
        64-octet limit; an over-long value keeps a hash suffix rather than being cut to a prefix
        another run could share.
        """
        raw = f"{self.run_id}-{self.name}-redis-{'on' if redis_enabled else 'off'}".lower()
        label = re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]", "-", raw)).strip("-")
        parent = os.environ.get(CELL_DNS_PARENT_ENV, "").strip().lower().rstrip(".")
        budget = min(_DNS_LABEL_MAX, _ACM_DOMAIN_MAX - len(f".{CELL_DNS_SUBDOMAIN}.{parent}"))
        if budget < 16:
            raise ProvisionError(f"{self.name}: {CELL_DNS_PARENT_ENV}={parent!r} leaves no room for a "
                                 "cell label under ACM's 64-octet domain limit")
        if len(label) > budget:
            digest = hashlib.sha256(raw.encode()).hexdigest()[:10]
            label = f"{label[:budget - 11].rstrip('-')}-{digest}"
        return label

    def cell_domain(self, redis_enabled: bool) -> tuple[str, str] | None:
        """(fqdn, hosted zone id) for this cell, or None when the repository variables are unset.

        Both variables or neither: one without the other is an owner misconfiguration and refuses
        rather than silently provisioning plain HTTP.
        """
        if not self.spec.cell_domain:
            return None
        if self.spec.cell_domain_optional_on_root and not all(
                self._root_declares(v) for v in self.spec.cell_domain_inputs):
            return None
        zone = os.environ.get(CELL_DNS_ZONE_ENV, "").strip()
        parent = os.environ.get(CELL_DNS_PARENT_ENV, "").strip().lower().rstrip(".")
        if not zone and not parent:
            return None
        if not zone or not parent:
            missing = CELL_DNS_ZONE_ENV if not zone else CELL_DNS_PARENT_ENV
            raise ProvisionError(f"{self.name}: {missing} is unset while the other cell DNS variable is "
                                 "set; set both (owner step in e2e/README.md) or neither")
        if not _ZONE_ID.fullmatch(zone):
            raise ProvisionError(f"{self.name}: {CELL_DNS_ZONE_ENV} is not a Route53 hosted zone id")
        if not _DNS_NAME.fullmatch(parent):
            raise ProvisionError(f"{self.name}: {CELL_DNS_PARENT_ENV} is not a DNS name")
        return f"{self.cell_domain_label(redis_enabled)}.{CELL_DNS_SUBDOMAIN}.{parent}", zone

    def _domain_vars(self, redis_enabled: bool, *, destroy: bool) -> list[str]:
        try:
            domain = self.cell_domain(redis_enabled)
        except ProvisionError:
            if destroy:
                # Destroy removes what the state holds whatever the inputs; it never refuses.
                return []
            raise
        if domain is None:
            return []
        undeclared = [v for v in self.spec.cell_domain_inputs if not self._root_declares(v)]
        if undeclared:
            if destroy:
                return []
            raise ProvisionError(f"{self.name}: {CELL_DNS_ZONE_ENV} is set but the pinned root does not "
                                 f"declare {', '.join(undeclared)}")
        fqdn, zone = domain
        values = [f"-var=domain_name={fqdn}", f"-var=route53_zone_id={zone}"]
        # Owner decision 8 of 2026-10-10: an HTTPS cell answers plain HTTP on port 80 with a redirect
        # to its HTTPS listener (the security-headers canary asserts it). Only on this TLS path: a
        # plain-HTTP cell must not redirect to a port 443 that serves nothing. Passed only when the
        # pinned examples/aws root declares the variable (same name as the aws-ecs module input).
        if self.spec.alb_http_redirect and self._root_declares("alb_enable_http_redirect"):
            values.append("-var=alb_enable_http_redirect=true")
        return values

    def https_redirect_expectation(self, redis_enabled: bool) -> tuple[bool, str]:
        """(expected, reason): whether this cell is an HTTPS load-balancer cell whose plain-HTTP
        listener must redirect to HTTPS. A cell that is not one says why, for a `blocked` canary row."""
        if not self.spec.cell_domain or not self.spec.alb_http_redirect:
            return False, (f"{self.name} has no load-balancer HTTPS listener behind a custom domain "
                           "(an API Gateway endpoint serves HTTPS only), so no HTTP->HTTPS redirect "
                           "is provisioned")
        try:
            domain = self.cell_domain(redis_enabled)
        except ProvisionError as e:
            return False, str(e)
        if domain is None:
            return False, (f"{self.name} is a plain-HTTP cell ({CELL_DNS_ZONE_ENV}/{CELL_DNS_PARENT_ENV} "
                           "unset: no TLS listener), so no HTTP->HTTPS redirect is provisioned")
        return True, f"HTTPS cell {domain[0]}"

    def _cell_dns_leftovers(self, redis_enabled: bool, *, run=subprocess.run) -> None:
        """After a successful destroy: this cell's certificate and records must be gone.

        Read-only. A record or certificate of THIS cell still present, or a listing that cannot be
        read, fails teardown closed (a stranded certificate or record is a leftover like any other,
        and an unverified cleanup is not a verified one). Other `*.cert.<parent>` names
        are listed as a warning only: they may belong to cells of a concurrent run.
        """
        try:
            domain = self.cell_domain(redis_enabled)
        except ProvisionError:
            return
        if domain is None:
            return
        fqdn, zone = domain
        parent = fqdn.split(".", 1)[1]  # cert.<parent>

        def aws(*args: str):
            return run(["aws", *args, "--output", "json"], text=True, capture_output=True, check=False)

        records = aws("route53", "list-resource-record-sets", "--hosted-zone-id", zone)
        certificates = aws("acm", "list-certificates", "--region", self.region)
        if records.returncode or certificates.returncode:
            # Unverified cleanup is not cleanup: the teardown gate must be able to fail.
            raise ProvisionError(f"{self.name} teardown could not verify {fqdn} was removed: listing the "
                                 "hosted zone records or ACM certificates failed")
        names = sorted({str(r.get("Name", "")).lower().rstrip(".")
                        for r in json.loads(records.stdout or "{}").get("ResourceRecordSets", [])})
        harness = [n for n in names if n.endswith("." + parent)]
        own = [n for n in harness if n == fqdn or n.endswith("." + fqdn)]
        own_certs = [c for c in json.loads(certificates.stdout or "{}").get("CertificateSummaryList", [])
                     if str(c.get("DomainName", "")).lower().rstrip(".") == fqdn]
        others = [n for n in harness if n not in own]
        if others:
            print(f"::warning title=cell DNS names present::{len(others)} other *.{parent} record(s) "
                  f"remain (live cells of a concurrent run, or strands): {', '.join(others[:20])}",
                  flush=True)
        if own or own_certs:
            raise ProvisionError(f"{self.name} teardown left {fqdn} behind: "
                                 f"{len(own)} Route53 record(s), {len(own_certs)} ACM certificate(s)")

    def _runner_cidr(self, env_name: str) -> str:
        """The ephemeral runner's own address, validated as a single IPv4 /32.

        A /32 is the point: these vars punch a hole in a security group, and the only caller that has
        any business coming through it is the one runner doing the certifying. Anything wider is
        rejected rather than quietly applied.
        """
        return self._host_cidr(os.environ.get(env_name, ""), env_name)

    def _host_cidr(self, raw_cidr: str, label: str) -> str:
        raw_cidr = raw_cidr.strip()
        try:
            cidr = ipaddress.ip_network(raw_cidr, strict=True)
        except ValueError as exc:
            raise ProvisionError(
                f"{self.name}: {label} must be a valid runner CIDR, got {raw_cidr!r}"
            ) from exc
        if cidr.version != 4 or cidr.prefixlen != 32:
            raise ProvisionError(
                f"{self.name}: {label} must be a single IPv4 /32, got {raw_cidr!r}"
            )
        return raw_cidr

    @staticmethod
    def _resolve_var_file(relative_path: str) -> Path:
        repo_root = Path(__file__).resolve().parents[2]
        path = (repo_root / relative_path).resolve()
        if not path.is_file():
            raise ProvisionError(f"ephemeral Terraform var file not found: {path}")
        return path

    _TRANSITION_INPUTS = ".honua-transition-vars.json"

    def _write_transition_vars(self, root: Path, variables, redis_enabled: bool) -> None:
        """Private argv travels only inside the existing encrypted state archive, never a receipt."""
        path = root / self._TRANSITION_INPUTS
        if path.is_symlink():
            raise ProvisionError("private transition inputs must not be a symlink")
        document = {"schema": "honua.private-transition-inputs/v1", "runId": str(self.run_id),
                    "target": self.name, "redisEnabled": redis_enabled, "variables": variables}
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as output:
            os.fchmod(output.fileno(), 0o600)
            json.dump(document, output)

    def _read_transition_vars(self, root: Path, redis_enabled: bool, *, required=False):
        path = root / self._TRANSITION_INPUTS
        if not path.exists():
            if required:
                raise ProvisionError("exact transition inputs missing from the sealed provision state")
            return None
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ProvisionError("sealed transition inputs must remain private")
        record = json.loads(path.read_text())
        variables = record.get("variables")
        if (record.get("schema") != "honua.private-transition-inputs/v1" or record.get("runId") != str(self.run_id)
                or record.get("target") != self.name or record.get("redisEnabled") is not redis_enabled
                or not isinstance(variables, list) or not variables or not all(isinstance(v, str) for v in variables)):
            raise ProvisionError("sealed transition inputs belong to another run or topology")
        return variables

    def provision(self, redis_enabled: bool = False) -> str:
        root = self._iac_root()
        if root is None:
            raise ProvisionError(f"{self.name}: honua-iac root not found (set HONUA_IAC_DIR)")
        self._last_vars = self._vars(redis_enabled)
        self._workdir = root
        if getattr(self, "transition_release", None) is not None:
            self._write_transition_vars(root, self._last_vars, redis_enabled)
        if self.spec.cell_domain:
            domain = self.cell_domain(redis_enabled)
            if domain is None:
                print(f"{self.name}: {CELL_DNS_ZONE_ENV}/{CELL_DNS_PARENT_ENV} unset, or the pinned root "
                      "has no domain inputs; the cell keeps its default endpoint (the plain-HTTP load "
                      "balancer, or the execute-api URL; no per-run HTTPS hostname, honua-release#450)",
                      flush=True)
            else:
                print(f"{self.name}: HTTPS cell hostname {domain[0]} (ACM DNS validation in the hosted "
                      "zone; the apply waits for issuance)", flush=True)
        # _last_vars stays the open input set: update/rollback and the sealed transition inputs
        # re-apply it, and open_serving() applies it with the cell opened.
        closed = self._closes_until_migrated()
        if closed:
            print(f"{self.name}: applying with {SERVING_CLOSED_VAR}=true; the cell opens only after the "
                  "pre-serving migration is Ready (honua-server#6750)", flush=True)
        try:
            self._tf(root, "init", "-input=false", "-no-color")
            self._tf(root, "apply", "-auto-approve", *self._last_vars,
                     *((f"-var={SERVING_CLOSED_VAR}=true",) if closed else ()))
            self._serving_closed = closed
            out = self._tf(root, "output", "-raw", self.spec.endpoint_output)
        except subprocess.CalledProcessError as e:
            raise ProvisionError(f"{self.name} terraform failed: {e.stderr or e.stdout or e}") from e
        url = out.stdout.strip()
        if not url:
            raise ProvisionError(f"{self.name}: terraform applied but {self.spec.endpoint_output} was empty")
        return url

    def _exact_image_apply(self, image: str, *, redis_enabled: bool, extra_vars: tuple[str, ...] = (), capture_evidence: bool = False):
        """Apply the same restored cell, replacing only the reviewed immutable image/alias inputs."""
        self.validate_topology(redis_enabled)
        if not re.fullmatch(r"[a-z0-9][a-z0-9./_-]+@sha256:[0-9a-f]{64}", image):
            raise ProvisionError("update image must be a digest-addressed untagged repository")
        root = self._workdir or self._iac_root()
        if root is None:
            raise ProvisionError("update requires restored Terraform state")
        if not (root / "terraform.tfstate").is_file():
            raise ProvisionError("update refuses a missing local cell state")
        variables = list(self._last_vars or self._read_transition_vars(root, redis_enabled,
                         required=getattr(self, "transition_release", None) is not None) or self._vars(redis_enabled))
        names = {self.spec.image_var, *(v.split("=", 2)[1] for v in extra_vars)}
        variables = [v for v in variables if not any(v.startswith("-var=" + name + "=") for name in names)]
        variables += ["-var=" + self.spec.image_var + "=" + image, *extra_vars]
        try:
            # Save and apply an exact plan; do not re-plan different inputs after preflight.
            (root / "honua-update.tfplan").unlink(missing_ok=True)
            self._tf(root, "plan", "-input=false", "-out=honua-update.tfplan", *variables)
            if capture_evidence:
                plan = root / "honua-update.tfplan"
                if not plan.is_file() or plan.is_symlink() or not plan.stat().st_size:
                    raise ProvisionError("exact transition plan identity missing")
                plan_digest = "sha256:" + hashlib.sha256(plan.read_bytes()).hexdigest()
            if self.name == "aws-serverless" and redis_enabled:
                planned = json.loads(self._tf(root, "show", "-json", "honua-update.tfplan").stdout)
                for resource in planned.get("resource_changes", []):
                    change = resource.get("change", {})
                    if resource.get("type") == "aws_batch_job_definition":
                        if "delete" in change.get("actions", []):
                            raise ProvisionError("Lambda rollback requires retained active prior Batch definitions; plan would deregister one")
                        before, after = change.get("before") or {}, change.get("after") or {}
                        if (before.get("container_properties") != after.get("container_properties")
                                and after.get("deregister_on_new_revision") is not False):
                            raise ProvisionError("Lambda rollback requires deregister_on_new_revision=false before worker revision staging")
            self._tf(root, "apply", "-input=false", "-auto-approve", "honua-update.tfplan")
        except (OSError, subprocess.SubprocessError) as error:
            raise ProvisionError("exact candidate Terraform transition failed") from error
        finally:
            (root / "honua-update.tfplan").unlink(missing_ok=True)
        self._last_vars = variables
        self._workdir = root
        if getattr(self, "transition_release", None) is not None or (root / self._TRANSITION_INPUTS).exists():
            self._write_transition_vars(root, variables, redis_enabled)
        if capture_evidence:
            return {"actuator": "terraform-exact-apply", "status": "applied", "planSha256": plan_digest,
                    "imageDigest": image.rsplit("@", 1)[1]}

    def update(self, image: str, *, redis_enabled: bool = False, release=None, capture_evidence: bool = False):
        """ECS Redis-off's explicit Terraform actuator; never substitute it for a native backend."""
        if self.name != "aws-ecs" or redis_enabled:
            raise ProvisionError("exact Terraform update is only the ECS Redis-off actuator")
        root = self._workdir or self._iac_root()
        self._rollback_vars = list(self._last_vars or self._read_transition_vars(root, False,
                                   required=getattr(self, "transition_release", None) is not None) or self._vars(False))
        extra = () if release is None else ("-var=platform_release=" + json.dumps({"version": release.version,
            "serving_artifact_reference": image, "workers": [{"runtime_profile": "managed", "artifact_reference": release.image}]},
            separators=(",", ":")),)
        return self._exact_image_apply(image, redis_enabled=False, extra_vars=extra, capture_evidence=capture_evidence)

    def rollback(self, *, capture_evidence: bool = False):
        variables = getattr(self, "_rollback_vars", None)
        if not variables:
            raise ProvisionError("no retained exact Terraform baseline for rollback")
        image = [value.split("=", 2)[2] for value in variables
                 if value.startswith("-var=" + self.spec.image_var + "=")]
        if len(image) != 1:
            raise ProvisionError("retained Terraform baseline image is ambiguous")
        self._last_vars = variables
        return self._exact_image_apply(image[0], redis_enabled=False, capture_evidence=capture_evidence)

    def stage_lambda(self, image: str, previous_version: str, *, redis_enabled: bool, release=None) -> None:
        """Publish B while live remains pinned to A; the supported alias backend performs exposure."""
        if self.name != "aws-serverless" or not previous_version.isdigit() or int(previous_version) < 1:
            raise ProvisionError("Lambda staging requires a published retained alias version")
        if not self._root_declares("lambda_alias_version"):
            raise ProvisionError("pinned Lambda root cannot retain the baseline alias during staging")
        extra = ["-var=lambda_alias_version=" + previous_version]
        if release is not None:
            extra.append("-var=platform_release=" + json.dumps({"version": release.version,
                "serving_artifact_reference": image, "workers": [{"runtime_profile": "managed", "artifact_reference": release.image}]},
                separators=(",", ":")))
            if redis_enabled:
                extra.append("-var=gp_batch_image=" + release.image)
        self._exact_image_apply(image, redis_enabled=redis_enabled, extra_vars=tuple(extra))

    def teardown(self, redis_enabled: bool | None = None) -> None:
        # Fail-closed: a destroy that does not complete has left real, billing AWS resources behind
        # (honua-iac#142), so it raises instead of being swallowed. The caller (run_cloud / the
        # backstop reaper) turns that into a red cell, which is the only honest verdict for a cell
        # that stranded its own infrastructure.
        root = self._workdir or self._iac_root()
        if root is None:
            return
        mode = False if redis_enabled is None else redis_enabled
        self._last_vars = self._last_vars or self._read_transition_vars(root, mode)
        if self.name == "aws-serverless":
            from normal_cell_retirement import retire
            try:
                retire(self, root, self._last_vars or self._vars(mode, destroy=True), mode)
            except Exception as error:
                # Name the AWS error code and operation (never the message, which carries ARNs): a bare
                # "ClientError" hid an AccessDenied that stranded every Lambda cell for days.
                code = getattr(error, "response", {}).get("Error", {}).get("Code") if hasattr(error, "response") else None
                detail = f" ({code} on {getattr(error, 'operation_name', '?')})" if code else ""
                raise ProvisionError(f"{self.name} reviewed retirement failed: {type(error).__name__}{detail}") from error
            return
        try:
            destroy = self._tf(root, "destroy", "-auto-approve",
                               *(self._last_vars or self._vars(mode, destroy=True)), check=False)
        except OSError as error:
            raise ProvisionError(f"{self.name} teardown failed: {error}") from error
        if destroy.returncode != 0:
            detail = (destroy.stderr or destroy.stdout or "terraform destroy returned nonzero").strip()
            raise ProvisionError(f"{self.name} teardown failed: {detail}")
        self._cell_dns_leftovers(mode)

    def admit(self, endpoint: str, cidr: str, *, redis_enabled: bool = False, run=subprocess.run) -> None:
        """Add one runner /32 to the security groups of the load balancer that serves `endpoint`.

        The journey runs on a second, credential-free runner (honua-release#381); the ALB was opened
        only to the provisioning runner. The rule disappears with the security group at teardown.
        """
        if not self.spec.needs_runner_alb_access:
            return
        cidr = self._host_cidr(cidr, "journey runner CIDR")
        url = urllib.parse.urlsplit(endpoint)
        host = (url.hostname or "").lower()
        port = url.port or (443 if url.scheme == "https" else 80)

        def aws(*args: str) -> subprocess.CompletedProcess:
            return run(["aws", *args, "--region", self.region, "--output", "json"],
                       text=True, capture_output=True, check=False)

        listing = aws("elbv2", "describe-load-balancers")
        if listing.returncode:
            raise ProvisionError(f"{self.name}: could not list load balancers to admit the journey runner")
        balancers = json.loads(listing.stdout).get("LoadBalancers", [])
        if not any(str(b.get("DNSName", "")).lower() == host for b in balancers):
            # A per-run HTTPS hostname (honua-release#450) is a Route53 alias of the cell's ALB.
            host = self._alias_target(host, aws) or host
        groups = [group for balancer in balancers
                  if str(balancer.get("DNSName", "")).lower() == host
                  for group in balancer.get("SecurityGroups", [])]
        if not groups:
            raise ProvisionError(f"{self.name}: no load balancer serves {host!r}")
        permission = json.dumps([{"IpProtocol": "tcp", "FromPort": port, "ToPort": port,
                                  "IpRanges": [{"CidrIp": cidr, "Description": "honua-release#381 journey runner"}]}])
        for group in groups:
            result = aws("ec2", "authorize-security-group-ingress", "--group-id", group,
                         "--ip-permissions", permission)
            if result.returncode and "InvalidPermission.Duplicate" not in (result.stderr or ""):
                raise ProvisionError(f"{self.name}: could not admit the journey runner to {group}")

    @staticmethod
    def _alias_target(host: str, aws) -> str | None:
        """The load balancer DNS name the cell hosted zone aliases `host` to, or None."""
        zone = os.environ.get(CELL_DNS_ZONE_ENV, "").strip()
        if not zone or not _ZONE_ID.fullmatch(zone):
            return None
        listing = aws("route53", "list-resource-record-sets", "--hosted-zone-id", zone,
                      "--start-record-name", host, "--start-record-type", "A", "--max-items", "1")
        if listing.returncode:
            return None
        for record in json.loads(listing.stdout or "{}").get("ResourceRecordSets", []):
            if (str(record.get("Name", "")).lower().rstrip(".") == host and record.get("Type") == "A"
                    and record.get("AliasTarget")):
                target = str(record["AliasTarget"].get("DNSName", "")).lower().rstrip(".")
                return target.removeprefix("dualstack.")
        return None

    def _state_secrets(self, names: tuple[str, ...]) -> list[str]:
        """The cell's Secrets Manager values named `names`, read from Terraform state in memory."""
        if self._workdir is None:
            raise ProvisionError("cloud database is not provisioned")
        state = json.loads(self._tf(self._workdir, "show", "-json").stdout)

        def walk(module):
            for resource in module.get("resources", []):
                if resource.get("type") == "aws_secretsmanager_secret_version" and resource.get(
                        "name") in names:
                    yield resource["values"]["secret_string"]
            for child in module.get("child_modules", []):
                yield from walk(child)

        return list(walk(state["values"]["root_module"]))

    def _connection_string(self) -> str:
        values = self._state_secrets(("db_connection", "connection_string"))
        if len(values) != 1:
            raise ProvisionError("cell must have exactly one database connection secret")
        return values[0]

    def seed_database(self, sql: str) -> dict:
        """Use this cell's existing connection secret in memory; never persist or log it."""
        parts = dict(part.split("=", 1) for part in self._connection_string().split(";") if "=" in part)
        parts = {k.strip().lower(): v for k, v in parts.items()}
        connection = {"host": parts["host"], "port": int(parts.get("port", "5432")),
            "databaseName": parts["database"], "username": parts["username"],
            "password": parts["password"], "provider": "PostGIS", "sslRequired": True,
            "sslMode": "Require"}
        env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}
        env.update(PGHOST=connection["host"], PGPORT=str(connection["port"]),
            PGDATABASE=connection["databaseName"], PGUSER=connection["username"],
            PGPASSWORD=connection["password"], PGSSLMODE="require", PGCONNECT_TIMEOUT="30")
        result = subprocess.run(["psql", "-v", "ON_ERROR_STOP=1"], input=sql, text=True,
                                env=env, capture_output=True, timeout=120)
        if result.returncode:
            raise ProvisionError("cloud fixture SQL failed")
        # The runner seeds over the direct instance endpoint (the proxy is VPC-only), but the data
        # source the server registers is queried from inside the VPC by every Lambda instance. On a
        # proxied cell it must go through the proxy, or each scaled-out instance opens its own pool
        # straight to the db.t3.micro and the demo/journey reads hit 53300 (run 39603816191: ~45
        # direct connections beside the proxy's 25 while S9 ran; honua-iac rds-proxy.tf routing).
        # AwsEksTarget reuses this seed unbound and declares no proxy output.
        lookup = getattr(self, "_rds_proxy_endpoint", None)
        proxy = lookup() if callable(lookup) else None
        if proxy:
            connection["host"] = proxy
        return connection

    def _rds_proxy_endpoint(self) -> str | None:
        """The cell root's `rds_proxy_endpoint` output when the root declares one and it is set."""
        try:
            out = self._tf(self._workdir, "output", "-json", "rds_proxy_endpoint", check=False)
        except (OSError, subprocess.SubprocessError, TypeError):
            return None
        if getattr(out, "returncode", 1) != 0:
            return None
        try:
            value = json.loads(out.stdout or "null")
        except ValueError:
            return None
        if isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", value.strip().lower()):
            return value.strip().lower()
        return None


    MIGRATE_PORT = 18080
    MIGRATE_ATTEMPTS = 60
    MIGRATE_DELAY_SECONDS = 5.0
    _PASSTHROUGH_ENV = ("PATH", "HOME", "LANG", "DOCKER_HOST", "DOCKER_CONFIG")

    def migrate(self, redis_enabled: bool = False, *, run=subprocess.run, probe=None,
                sleep=time.sleep) -> dict:
        """Migrate the cell's database with the generic server image, stop it, then open the cell.

        The image runs on this runner (the cell's RDS admits the runner's /32) with migrations
        enabled and the cell's own connection, admin password and key settings, until
        /healthz/ready answers 200. Secrets reach docker through the process environment
        (`-e NAME` with no value), never argv. Raises ProvisionError with the reason; the container
        is always removed. A cell provisioned closed is opened only after Ready (open_serving); a
        failed migration leaves it closed for teardown.
        """
        result = self._run_migration(redis_enabled, run=run, probe=probe, sleep=sleep)
        result["servingOpened"] = self.open_serving()
        return result

    def open_serving(self) -> bool:
        """Second apply of a cell provisioned closed: the same open inputs as the first apply, with
        the cell opened. Only reserved concurrency changes (the module sizes pools and environments
        from the open values). Returns False when the cell was never closed (nothing to do)."""
        if not self._serving_closed:
            return False
        root = self._workdir or self._iac_root()
        if root is None:
            raise ProvisionError(f"{self.name}: cannot open the cell: honua-iac root not found")
        try:
            self._tf(root, "apply", "-auto-approve", *self._last_vars, f"-var={SERVING_CLOSED_VAR}=false")
        except subprocess.CalledProcessError as e:
            raise ProvisionError(f"{self.name}: migration Ready, but the apply opening the cell failed: "
                                 f"{e.stderr or e.stdout or e}") from e
        self._serving_closed = False
        print(f"{self.name}: migration Ready; cell opened ({SERVING_CLOSED_VAR}=false)", flush=True)
        return True

    def _migration_key_environment(self) -> tuple[dict[str, str], list[str]]:
        if self._root_declares(CUSTODY_VAR):
            credentials = {key: os.environ.get(key, "") for key in AWS_TEMPORARY_CREDENTIALS}
            if not all(credentials.values()):
                raise ProvisionError(f"{self.name}: the managed pre-serving migration requires a temporary AWS session")
            runtime = AwsManagedCustody.from_environment().runtime_env()
            return {**runtime, **credentials, "AWS_REGION": self.region}, list(credentials.values())
        master_keys = self._state_secrets(("master_key",))
        if len(master_keys) == 1:
            return {"Security__ConnectionEncryption__MasterKey": master_keys[0]}, master_keys
        return {}, []

    def _run_migration(self, redis_enabled: bool, *, run, probe, sleep) -> dict:
        image = os.environ.get(self.spec.migrate_image_env, "").strip()
        if not image:
            raise ProvisionError(f"{self.name}: {self.spec.migrate_image_env} is unset; cannot migrate")
        connection = self._connection_string()
        admin = self.admin_api_key
        name = f"honua-migrate-{self.name}-{'r' if redis_enabled else 'n'}-{self.run_id}"[:63]
        env = {k: os.environ[k] for k in self._PASSTHROUGH_ENV if k in os.environ}
        server_env = {
            "HONUA_SKIP_MIGRATIONS": "false",
            "ConnectionStrings__DefaultConnection": connection,
            "HONUA_ADMIN_PASSWORD": admin,
            "Licensing__Mode": "Disabled",
            "HostValidation__AllowedHosts": "*",
            "AllowedHosts": "*",
        }
        custody_env, custody_secrets = self._migration_key_environment()
        server_env.update(custody_env)
        hidden = [v for v in (connection, admin) if v] + custody_secrets
        env.update(server_env)
        probe = probe or self._probe_ready
        url = f"http://127.0.0.1:{self.MIGRATE_PORT}/healthz/ready"
        result: dict = {"image": image, "path": "/healthz/ready", "ready": False, "attempts": 0}
        started = run(["docker", "run", "-d", "--name", name,
                       "-p", f"127.0.0.1:{self.MIGRATE_PORT}:8080",
                       *(arg for key in server_env for arg in ("-e", key)), image],
                      text=True, capture_output=True, env=env, check=False)
        try:
            if started.returncode:
                raise ProvisionError(f"{self.name}: migration container did not start: "
                                     + self._redact(started.stderr or started.stdout, hidden))
            last = None
            for attempt in range(1, self.MIGRATE_ATTEMPTS + 1):
                result["attempts"] = attempt
                last = probe(url)
                if last == 200:
                    result.update(ready=True, status=200)
                    return result
                state = run(["docker", "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", name],
                            text=True, capture_output=True, check=False)
                running, _, code = (state.stdout or "").strip().partition(" ")
                if state.returncode == 0 and running == "false":
                    raise ProvisionError(f"{self.name}: migration container exited {code or '?'} before "
                                         "Ready: " + self._container_tail(name, run, hidden))
                if attempt < self.MIGRATE_ATTEMPTS:
                    sleep(self.MIGRATE_DELAY_SECONDS)
            raise ProvisionError(f"{self.name}: migration never reported Ready at /healthz/ready "
                                 f"(last status {last}) after {self.MIGRATE_ATTEMPTS} probes: "
                                 + self._container_tail(name, run, hidden))
        finally:
            run(["docker", "rm", "-f", name], text=True, capture_output=True, check=False)

    @staticmethod
    def _probe_ready(url: str) -> int:
        try:
            with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310 - loopback only
                return response.status
        except urllib.error.HTTPError as error:
            return error.code
        except OSError:
            return 0

    @staticmethod
    def _redact(text: str, hidden: list[str]) -> str:
        text = (text or "").strip()
        for value in hidden:
            text = text.replace(value, "[redacted]")
        text = re.sub(r"(?i)(password|pwd|masterkey|api[-_]?key)(\s*[=:]\s*)[^;\s\"']+",
                      r"\1\2[redacted]", text)
        return text[-2000:]

    def _container_tail(self, name: str, run, hidden: list[str]) -> str:
        logs = run(["docker", "logs", "--tail", "20", name], text=True, capture_output=True, check=False)
        return self._redact((logs.stdout or "") + (logs.stderr or ""), hidden) or "no container output"


# With Redis connected outside Development/Test the server enables the durable operation secret
# channel and exits at startup unless Operations:SecretChannel:KeyRingCertificatePath names a
# certificate. Both AWS roots take it from an operator-owned Secrets Manager secret and refuse a Redis
# plan without the ARN: examples/aws injects it through ECS task secrets (honua-iac#216), and
# examples/aws-serverless hands the Lambda an aws:secretsmanager: reference the server resolves with
# the function role. Only the ARN crosses into Terraform; the KMS key is needed only for a
# customer-managed key. Passed on Redis-on cells only, and only when the pinned root declares them.
_OPERATION_KEY_RING_ENV_VARS = (
    ("HONUA_AWS_OPERATION_KEY_RING_SECRET_ARN", "operation_key_ring_certificate_secret_arn"),
    ("HONUA_AWS_OPERATION_KEY_RING_SECRET_KMS_KEY_ARN", "operation_key_ring_certificate_secret_kms_key_arn"),
)
_OPERATION_KEY_RING_REQUIRED_VARS = ("operation_key_ring_certificate_secret_arn",)

# Without AuditLog:ChainVerification:Key the server still serves and writes audit rows, but scheduled
# hash-chain verification never succeeds and its audit-chain-integrity health check is Unhealthy. The
# roots take an operator-owned Secrets Manager secret (ECS task secrets; a Lambda/Batch
# aws:secretsmanager: reference). Recommended, not required: passed on every cell when set and
# declared, never refused when unset.
_AUDIT_CHAIN_KEY_ENV_VARS = (
    ("HONUA_AWS_AUDIT_CHAIN_KEY_SECRET_ARN", "audit_chain_key_secret_arn"),
    ("HONUA_AWS_AUDIT_CHAIN_KEY_SECRET_KMS_KEY_ARN", "audit_chain_key_secret_kms_key_arn"),
)

# The typed-operation policy every ECS and Lambda cell runs with.
#
# The cells run the server image's default environment, Production: neither iac module sets
# ASPNETCORE_ENVIRONMENT. honua-server's src/Honua.Server/appsettings.Production.json enables
# Operations:Policy with DefaultDecision Deny ("Operations require an explicit production policy
# rule."), and src/Honua.Server/Features/Operations/OperationRuntimeStartupValidator.cs refuses to
# boot in Production unless that policy is enabled with a fail-closed default. Every local journey
# and e2e stack runs ASPNETCORE_ENVIRONMENT=Development, where the policy is inert, so the Production
# policy was first exercised by e2e-cloud-aws run 38066103745 (aws-serverless, redis-on), whose
# journey stage 3 recorded:
#   3.execution fail | service.publish did not complete for the operator (status=Denied;
#   requiresApproval=false; policyOutcome=Deny; authorizationOutcome=authorized;
#   message="Operations require an explicit production policy rule.")
# No cell can pass stage 3, or run any typed operation, without explicit rules.
#
# Rules are Operations:Policy:Rules:{i}:{OperationId,Tier,Role,Decision,Reason,ApprovalLane},
# first match wins, OperationId "*" is a wildcard and Role is matched case-insensitively against the
# caller's role claims (src/Honua.Core/Features/Operations/Policy/OperationPolicyOptions.cs,
# .../Policy/Services/ConfigurableOperationPolicyDecisionPoint.cs). The roles an API key receives
# (src/Honua.Hosting/Features/Authentication/ApiKeyAuthenticationHandler.cs, AdminApiKeyPermission.cs):
#   * scoped-admin-key: the journey operator (admin:write) and approver (admin:approve) keys
#     (certification/terminal-journey/local_fixture.py GRANTS) and any narrowly granted admin key;
#   * admin: the bootstrap password admin and admin / * / admin:* keys;
#   * layer-write-key (the proposer, write:journey) and scoped-api-key (the viewer) get no rule.
# The proposer's publication goes through the Studio proposal path (journey stages 7-8), which does
# not ride on these rules, and the default stays Deny so the cell is still an honest Production
# topology. honua-iac's operations_policy_rules variable (examples/aws and examples/aws-serverless)
# flattens the list into Operations__Policy__Rules__{i}__* environment entries; the harness passes it
# only when the pinned root declares it, so an older iac pin passes nothing and the receipt keeps
# recording the Deny. Reasons stay short: they land in the Lambda environment, which is capped at 4 KB.
CELL_OPERATION_POLICY_RULES: tuple[tuple[tuple[str, str], ...], ...] = (
    (("operation_id", "*"), ("role", "scoped-admin-key"), ("decision", "Allow"),
     ("reason", "Release cell: scoped admin keys run typed operations")),
    (("operation_id", "*"), ("role", "admin"), ("decision", "Allow"),
     ("reason", "Release cell: bootstrap and full admins run typed operations")),
)


def _hcl_string(value: str) -> str:
    # Only plain literals: a quote, backslash or template sequence would change what terraform parses.
    if any(token in value for token in ('"', "\\", "${", "%{")) or not value.isprintable():
        raise ValueError(f"not a plain HCL string literal: {value!r}")
    return f'"{value}"'


def hcl_object_list(rows) -> str:
    """An HCL list-of-objects literal for a complex-typed `-var=name=<literal>` argument. Terraform
    parses a -var value for a list(object) variable as an HCL expression; the harness passes argv
    without a shell, so the literal needs no extra quoting."""
    return "[" + ",".join("{" + ",".join(f"{key}={_hcl_string(value)}" for key, value in row) + "}"
                          for row in rows) + "]"


OPERATIONS_POLICY_RULES_VAR = "operations_policy_rules=" + hcl_object_list(CELL_OPERATION_POLICY_RULES)

# Studio end-user authorization on every ECS and Lambda cell. honua-server admits non-admin
# principals to the Studio lifecycle API only when Studio:EndUserAuthorization:Enabled is true.
# The local journey compose sets Studio__EndUserAuthorization__Enabled=true
# (certification/terminal-journey/targets/build-compose.yml); the cloud cells did not, so on
# e2e-cloud-aws run 38091905679 (aws-ecs, redis-on) journey stage 6 failed with HTTP 403 on
# GET /api/v1/studio/package-families for the proposer (role layer-write-key). honua-iac's root
# input studio_end_user_authorization (bool, examples/aws and examples/aws-serverless) renders the
# setting; it is passed only when the pinned root declares it, so an older pin passes nothing.
STUDIO_END_USER_AUTHORIZATION_VAR = "studio_end_user_authorization=true"
# S10 large-import (honua-release#548, owner decision 24): both upload paths cap a staged file at
# max(BackgroundJobThresholdBytes, MaxMemoryBytes), 100 MiB each by default, so a default cell has no
# file that can queue as a background import. The Redis-on cells lower the threshold to 64 MiB under
# the default 100 MiB MaxMemoryBytes, leaving the window (64 MiB, 100 MiB] the S10 fixture sits in.
# The roots render it as Import__Limits__BackgroundJobThresholdBytes; neither aws root declares the
# input yet (their additional_env is fixed in the root), so nothing is passed until honua-iac does.
IMPORT_BACKGROUND_THRESHOLD_VAR = "import_background_job_threshold_bytes=67108864"
# rc.2 DISCLOSED DEVIATION (release-session ruling 2026-11-03; founder: disclosure plus documented tuning;
# honua-server#6917). On the rc.2 candidate a 330k-feature publish exceeds the default 300 s
# LayerPublishing:MaterializationTimeoutSeconds, so the ECS Redis-on cell (the GA large-fixture cell of the normal
# target=all run; explicit serverless/EKS Preview dispatches also stage the large fixture on Redis-on and keep the
# default budget) applies the documented operator workaround: honua-iac's example-root tfvar
# layer_publishing_materialization_timeout_seconds (v0.6.4), rendered as LayerPublishing__
# MaterializationTimeoutSeconds. Passed only when the pinned root declares it; the S10 receipt records it.
LAYER_PUBLISH_TIMEOUT_VAR = "layer_publishing_materialization_timeout_seconds=600"
LAYER_PUBLISH_TIMEOUT_DEVIATION = {
    "setting": "LayerPublishing__MaterializationTimeoutSeconds", "value": 600, "default": 300,
    "via": "honua-iac example-root tfvar layer_publishing_materialization_timeout_seconds",
    "reason": "disclosed rc.2 limitation: large-layer publish slower than rc.1 (honua-server#6917)",
}

# Optional Bedrock model for an opt-in cell (e2e-cloud-aws bedrock_model input). The same id must
# satisfy honua-iac's bedrock_ai_model validation: exact Claude or OpenAI GPT ids or us. profiles.
BEDROCK_MODEL_ENV = "HONUA_BEDROCK_AI_MODEL"
# Same limits as certification/terminal-journey/targets/build-compose.yml for the local canary.
STUDIO_AI_PROXY_LIMITS = ("{max_prompt_characters=400000,max_request_bytes=4194304,"
                          "max_event_bytes=4194304,max_response_bytes=8388608}")
BEDROCK_MODEL = re.compile(r"(us[.])?(anthropic[.]claude-[a-z0-9-]+(-v[0-9]+:[0-9]+)?|openai[.]gpt-[a-z0-9.-]+)")

# The two terraform-output cells. EKS is a separate, heavier target (cluster + Helm + LB).
SERVERLESS_SPEC = TfTargetSpec(
    name="aws-serverless",
    # Same explicit, fail-closed Bedrock opt-in as ECS; absent root inputs refuse provisioning.
    opt_in_env="HONUA_ENABLE_BEDROCK_AI",
    opt_in_vars=("enable_bedrock_ai=true", "bedrock_ai_region=us-east-1"),
    root="infrastructure/terraform/examples/aws-serverless",
    image_env="HONUA_LAMBDA_IMAGE_URI",
    image_var="honua_image_uri",
    image_hint="ECR Lambda-AOT image (*-lambda-aot)",
    needs_runner_db_access=True,
    architecture_env="HONUA_LAMBDA_ARCHITECTURE",
    architecture_var="lambda_architectures",
    architecture_is_list=True,
    # The 2026.1 GA serverless cell is Lambda + AWS Batch geoprocessing (rc.3 fix unit C2). Passed
    # only when the pinned root declares them (honua-iac feat/lambda-batch-ga-cell exposes them on
    # examples/aws-serverless); the release account pre-creates AWSServiceRoleForBatch.
    # image_repository_policy_mode=reuse: the cell role's guardrail (ProtectMirrorRepo) denies
    # ecr:SetRepositoryPolicy on the shared honua-server mirror, whose owner-installed policy already
    # authorizes Lambda retrieval; "owned" mode (the module default) fails provisioning with
    # AccessDenied, which is what every nightly aws-serverless cell has recorded.
    # enable_control_plane_events=true: Lambda has no always-on host for the server's in-process
    # control-plane timers (job reconciliation, workflow schedules, sweeps), which only run while an
    # invocation is executing; on the first serverless journey run (38052304982) the stage 5 buffer
    # job stayed Queued past its budget. The pinned module's TriggerMode=Event path
    # (modules/aws-serverless/control-plane-events.tf) sets ControlPlane__TriggerMode=Event on the
    # API function and drives the same work from EventBridge: a reconcile Lambda on every Batch job
    # state change, a ~2-minute backstop and per-kind scheduled ticks. The event functions reuse the
    # API image (control_plane_events_image left empty) and the module's default tick cadences,
    # which mirror the in-process timers; JobReconciliation is already rate(1 minute), the
    # EventBridge Scheduler floor, so no faster schedule is possible for the 120 s stage 5 budget.
    declared_ephemeral_vars=("enable_gp_batch=true", "use_batch_service_linked_role=true",
                             # honua-iac#240: RDS Proxy caps the db.t3.micro connection budget
                             # regardless of Lambda scale-out (run 38133126673: 53300 on the API host).
                             "enable_rds_proxy=true",
                             # honua-iac#241: leave direct-session headroom on db.t3.micro (runner
                             # migrate/seed, PostGIS + role-defaults psql): 70% of ~87 max_connections
                             # = ~60 multiplexed proxy connections; ~21 of ~82 usable slots stay direct.
                             "rds_proxy_max_connections_percent=70",
                             # honua-server#6760: the host-start migration advisory lock and `set lock_timeout`
                             # pin a proxy connection per environment, and a frozen environment keeps its client
                             # until the proxy closes it idle (600 s default). On run 40961202761 a ~60-request
                             # demo burst pinned all 25 proxy connections for minutes and the stage 4 POST timed
                             # out at 30 s. 60 s releases them before the next stage (honua-iac#335).
                             "rds_proxy_idle_client_timeout_seconds=60",
                             "image_repository_policy_mode=reuse", "enable_control_plane_events=true",
                             OPERATIONS_POLICY_RULES_VAR, STUDIO_END_USER_AUTHORIZATION_VAR),
    # The manifest's generic server image, amd64 child by digest (resolved by e2e-cloud-aws.yml).
    env_vars=(("HONUA_GP_BATCH_IMAGE", "gp_batch_image"),),
    # Redis-on Lambda cells: the operation key-ring certificate secret (see above). An iac pin whose
    # serverless root predates these variables declares neither, so nothing is passed or refused.
    redis_env_vars=_OPERATION_KEY_RING_ENV_VARS,
    redis_required_vars=_OPERATION_KEY_RING_REQUIRED_VARS,
    # The audit-chain key reaches every Lambda cell. Lambda caps the function environment at 4 KB
    # and the Redis-on cell with the key ring, GP Batch and the audit-key reference once measured
    # 4118 bytes (run 38046060497, CreateFunction InvalidParameterValueException); honua-iac#230
    # (pinned from e218d17b) keeps that environment at ~2934 bytes and fails the plan with the size
    # whenever a root would exceed the cap, so the key is no longer withheld on Redis-on cells.
    optional_env_vars=_AUDIT_CHAIN_KEY_ENV_VARS,
    migrate_image_env="HONUA_MIGRATE_IMAGE",
    # honua-release#450 / honua-iac#232: the same per-run <label>.cert.<parent> HTTPS name as the
    # ECS cells, served by an API Gateway regional custom domain (DNS-validated ACM certificate,
    # $default stage mapping, Route53 alias; the module adds the name to HostValidation AllowedHosts)
    # and returned by honua_url. Only when the pinned root declares domain_name and route53_zone_id:
    # an older pin keeps its execute-api URL rather than refusing. No ALB, so no runner ingress
    # input and no HTTP redirect.
    cell_domain=True,
    cell_domain_inputs=("domain_name", "route53_zone_id"),
    cell_domain_optional_on_root=True,
    cors_allowed_origins=(DEMO_SITE_ORIGIN,),
    redis_on_declared_vars=(IMPORT_BACKGROUND_THRESHOLD_VAR,),
    # honua-server#5916 / honua-iac#243: a background import the Redis-on Lambda accepts runs on AWS
    # Batch only when the API function and the Batch workers share S3 file storage (else the Lambda
    # answers S10 with the typed 503, reasonCode shared-file-storage-required). Redis-off is not
    # given it: a Lambda without Redis has no durable runner and refuses with the same 503 whatever
    # its storage, which is what that cell records.
    file_storage_inputs=FILE_STORAGE_INPUTS,
    file_storage_bucket_env="HONUA_AWS_CELL_FILE_STORAGE_BUCKET",
)
ECS_SPEC = TfTargetSpec(
    name="aws-ecs",
    root="infrastructure/terraform/examples/aws",
    image_env="HONUA_ECS_IMAGE",
    image_var="honua_image",
    image_hint="container image (ghcr or ECR; immutable tag/digest)",
    # The manifest explicitly selects the proven architecture and excludes the broken ARM64 child.
    ephemeral_vars=("alb_deletion_protection=false",),
    declared_ephemeral_vars=("rds_deletion_protection=false", "enable_postgis=true",
                             OPERATIONS_POLICY_RULES_VAR, STUDIO_END_USER_AUTHORIZATION_VAR),
    # The workflow opts selected GA cells into Bedrock explicitly; defaults incur no model calls.
    opt_in_env="HONUA_ENABLE_BEDROCK_AI",
    opt_in_vars=("enable_bedrock_ai=true", "bedrock_ai_region=us-east-1"),
    # honua-iac#216: the operation key-ring certificate secret for Redis-on cells (see above).
    redis_env_vars=_OPERATION_KEY_RING_ENV_VARS,
    redis_required_vars=_OPERATION_KEY_RING_REQUIRED_VARS,
    optional_env_vars=_AUDIT_CHAIN_KEY_ENV_VARS,
    needs_runner_db_access=True,
    needs_runner_alb_access=True,
    architecture_env="HONUA_ECS_ARCHITECTURE",
    architecture_var="task_cpu_architecture",
    # honua-release#450: per-run HTTPS hostname and the demo pages' origin (top-demo, S9).
    cell_domain=True,
    alb_http_redirect=True,
    redis_on_scale_bucket_env="HONUA_AWS_CELL_FILE_STORAGE_BUCKET",
    cors_allowed_origins=(DEMO_SITE_ORIGIN,),
    redis_on_declared_vars=(IMPORT_BACKGROUND_THRESHOLD_VAR, LAYER_PUBLISH_TIMEOUT_VAR),
)


def serverless(**kw) -> TerraformTarget:
    return TerraformTarget(SERVERLESS_SPEC, **kw)


def ecs(**kw) -> TerraformTarget:
    return TerraformTarget(ECS_SPEC, **kw)
