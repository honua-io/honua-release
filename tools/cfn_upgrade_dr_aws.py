"""AWS CloudFormation, RDS, ECS, and live feature verification helpers for ARM64 upgrade/DR."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import ssl
import time
from typing import Any, Callable
import urllib.parse
import urllib.request

from launch_stack_aws import AwsCliAdapter, AwsCommandError
from reap_gate_stacks import ReaperConfig, ReapReport, database_instances, owned_run_stack, tear_down

DEFAULT_ADMIN_EMAIL = "launch-stack-gate@honua.io"
DEFAULT_DRILL_COLLECTION = "honua_upgrade_dr_probe"
HTTP_TIMEOUT_SECONDS = 20
READY_POLL_ATTEMPTS = 20
READY_POLL_SECONDS = 15
CFN_CAPABILITIES = ("CAPABILITY_IAM", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND")
DATABASE_GONE_CODES = frozenset({"DBInstanceNotFound", "DBInstanceNotFoundFault",
                                 "DBSnapshotNotFound", "DBSnapshotNotFoundFault"})
MAX_DATABASE_ID_LENGTH = 63
SEED_FEATURES = (
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-157.858, 21.307]},
     "properties": {"probe_key": "drill-1", "label": "Honolulu Baseline"}},
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-156.331, 20.798]},
     "properties": {"probe_key": "drill-2", "label": "Maui Baseline"}},
    {"type": "Feature", "geometry": {"type": "Point", "coordinates": [-155.583, 19.543]},
     "properties": {"probe_key": "drill-3", "label": "Hawaii Baseline"}},
)


@dataclass(frozen=True)
class ImageChangeSpec:
    stack_name: str
    image_uri: str
    change_set_name: str


@dataclass(frozen=True)
class FeatureTarget:
    base_url: str
    api_key: str
    collection: str = DEFAULT_DRILL_COLLECTION


@dataclass(frozen=True)
class RestoreNames:
    snapshot_id: str
    instance_id: str


def drill_suffix(stack_name: str) -> str:
    return hashlib.sha256(stack_name.encode("utf-8")).hexdigest()[:8]


def restore_names(db_id: str, stack_name: str) -> RestoreNames:
    def name(ending: str) -> str:
        return db_id[:MAX_DATABASE_ID_LENGTH - len(ending)].rstrip("-") + ending

    suffix = drill_suffix(stack_name)
    return RestoreNames(name(f"-snap-{suffix}"), name(f"-rst-{suffix}"))


def _reaper_config(config: Any) -> ReaperConfig:
    return ReaperConfig(region=config.region, cfn_role_arn=os.environ["HONUA_GATE_CFN_ROLE_ARN"])


def gate_account(config: Any) -> AwsCliAdapter:
    return AwsCliAdapter(_reaper_config(config))


def require_database_access(aws: Any, stack_name: str) -> None:
    """Stop before anything exists when the role may not read the databases the drill restores and removes."""
    absent = restore_names(stack_name, stack_name).instance_id
    try:
        aws("rds", "describe-db-instances", "--db-instance-identifier", absent)
    except AwsCommandError as error:
        if error.error_code not in DATABASE_GONE_CODES:
            raise RuntimeError(f"The drill needs to read its databases; no stack was created: {error}") from error


def stack_resources(cfn: Any, stack_name: str) -> dict[str, str]:
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    outputs = {item["OutputKey"]: item["OutputValue"] for item in stack.get("Outputs") or [] if "OutputKey" in item}
    resources = cfn.list_stack_resources(StackName=stack_name).get("StackResourceSummaries") or []
    by_id = {item["LogicalResourceId"]: item["PhysicalResourceId"] for item in resources if item.get("PhysicalResourceId")}
    db_id = outputs.get("DatabaseInstanceIdentifier") or by_id.get("Database", "")
    url = outputs.get("HonuaUrl") or outputs.get("ConsoleUrl") or ""
    cluster, service = by_id.get("Cluster", ""), by_id.get("Service", "")
    if not (db_id and cluster and service and url.startswith("https://")):
        raise RuntimeError("Launch Stack missing required Database, Cluster, Service, or HonuaUrl")
    return {
        "dbId": db_id,
        "cluster": cluster,
        "service": service,
        "baseUrl": url.rstrip("/"),
        "adminSecretArn": outputs.get("AdminSecretArn", ""),
    }


def _is_ready(ready_url: str, ctx: ssl.SSLContext) -> bool:
    try:
        with urllib.request.urlopen(ready_url, timeout=HTTP_TIMEOUT_SECONDS, context=ctx) as resp:
            return resp.status == 200
    except Exception:
        return False


def _wait_ready(ready_url: str, ctx: ssl.SSLContext) -> None:
    for attempt in range(READY_POLL_ATTEMPTS):
        if _is_ready(ready_url, ctx):
            return
        if attempt + 1 < READY_POLL_ATTEMPTS:
            time.sleep(READY_POLL_SECONDS)
    raise RuntimeError("Launch Stack did not reach /healthz/ready 200")


def _canonical_features_digest(features: list[dict[str, Any]]) -> tuple[int, str]:
    if not features:
        raise RuntimeError("Feature dataset is empty; cannot prove data preservation on zero features")
    normalized = [
        {"geometry": item.get("geometry"), "properties": item.get("properties")}
        for item in features
    ]
    normalized.sort(key=lambda row: json.dumps(row, sort_keys=True, separators=(",", ":")))
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return len(normalized), "sha256:" + hashlib.sha256(canonical).hexdigest()


def read_admin_api_key(secrets_client: Any, secret_arn: str) -> str:
    if not secret_arn:
        raise RuntimeError("Launch Stack output AdminSecretArn is required to seed and verify features")
    payload = secrets_client.get_secret_value(SecretId=secret_arn).get("SecretString") or ""
    parsed = json.loads(payload) if payload.strip().startswith("{") else {"apiKey": payload.strip()}
    key = str(parsed.get("apiKey") or parsed.get("adminApiKey") or parsed.get("password") or "").strip()
    if not key:
        raise RuntimeError("Admin secret payload missing usable API credential")
    return key


def seed_drill_features(target: FeatureTarget) -> tuple[int, str]:
    ctx = ssl.create_default_context()
    _wait_ready(f"{target.base_url}/healthz/ready", ctx)
    items_url = f"{target.base_url}/ogc/features/collections/{urllib.parse.quote(target.collection, safe='')}/items"
    for feature in SEED_FEATURES:
        req = urllib.request.Request(
            items_url,
            data=json.dumps(feature).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/geo+json", "X-API-Key": target.api_key},
        )
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS, context=ctx) as resp:
            if resp.status not in (200, 201):
                raise RuntimeError(f"Feature seed failed with HTTP {resp.status}")
    return read_live_features(target)


def read_live_features(target: FeatureTarget) -> tuple[int, str]:
    ctx = ssl.create_default_context()
    _wait_ready(f"{target.base_url}/healthz/ready", ctx)
    col = urllib.parse.quote(target.collection, safe="")
    url = f"{target.base_url}/ogc/features/collections/{col}/items?f=json&limit=1000"
    req = urllib.request.Request(url, headers={"X-API-Key": target.api_key})
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECONDS, context=ctx) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Feature query failed with HTTP {resp.status}")
        payload = json.loads(resp.read().decode("utf-8"))
    features = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(features, list):
        raise RuntimeError("Feature query response missing features list")
    return _canonical_features_digest(features)


def create_prior_stack(cfn: Any, config: Any, prior_uri: str) -> dict[str, str]:
    admin_email = os.environ.get("HONUA_GATE_ADMIN_EMAIL") or DEFAULT_ADMIN_EMAIL
    cfn.create_stack(
        StackName=config.stack_name,
        TemplateURL=config.template_url,
        RoleARN=os.environ["HONUA_GATE_CFN_ROLE_ARN"],
        Capabilities=list(CFN_CAPABILITIES),
        Tags=[{"Key": "HonuaGate", "Value": "true"}, {"Key": "HonuaGateAttempt", "Value": config.attempt_id}],
        Parameters=[
            {"ParameterKey": "CpuArchitecture", "ParameterValue": "ARM64"},
            {"ParameterKey": "Protection", "ParameterValue": "Contain"},
            {"ParameterKey": "WatchdogMode", "ParameterValue": "NotifyOnly"},
            {"ParameterKey": "NamePrefix", "ParameterValue": "honua-gate"},
            {"ParameterKey": "AdminEmail", "ParameterValue": admin_email},
            {"ParameterKey": "ServerImageUri", "ParameterValue": prior_uri},
        ],
    )
    cfn.get_waiter("stack_create_complete").wait(StackName=config.stack_name)
    return stack_resources(cfn, config.stack_name)


def apply_image_change_set(cfn: Any, spec: ImageChangeSpec) -> None:
    stack = cfn.describe_stacks(StackName=spec.stack_name)["Stacks"][0]
    existing_keys = {p["ParameterKey"] for p in stack.get("Parameters") or []}
    params = [{"ParameterKey": "ServerImageUri", "ParameterValue": spec.image_uri}]
    for key in sorted(existing_keys - {"ServerImageUri"}):
        params.append({"ParameterKey": key, "UsePreviousValue": True})
    cfn.create_change_set(
        StackName=spec.stack_name,
        ChangeSetName=spec.change_set_name,
        UsePreviousTemplate=True,
        Parameters=params,
        RoleARN=os.environ["HONUA_GATE_CFN_ROLE_ARN"],
        Capabilities=list(CFN_CAPABILITIES),
    )
    cfn.get_waiter("change_set_create_complete").wait(StackName=spec.stack_name, ChangeSetName=spec.change_set_name)
    cfn.execute_change_set(StackName=spec.stack_name, ChangeSetName=spec.change_set_name)
    cfn.get_waiter("stack_update_complete").wait(StackName=spec.stack_name)


def observed_ecs_arm64_digest(ecs: Any, cluster: str, service: str) -> tuple[str, str]:
    svc = ecs.describe_services(cluster=cluster, services=[service])["services"][0]
    task_def = ecs.describe_task_definition(taskDefinition=svc["taskDefinition"])["taskDefinition"]
    arch = str((task_def.get("runtimePlatform") or {}).get("cpuArchitecture", ""))
    honua = next((c for c in task_def["containerDefinitions"] if c.get("name") == "honua"),
                 task_def["containerDefinitions"][0])
    image = honua["image"]
    return arch, image.split("@", 1)[1] if "@" in image else ""


def _default_restored_db_verifier(restored: dict[str, Any], collection: str) -> tuple[int, str]:
    import psycopg

    endpoint = (restored.get("Endpoint") or {}).get("Address") or ""
    port = int((restored.get("Endpoint") or {}).get("Port") or 5432)
    conn_dsn = os.environ.get("HONUA_GATE_RESTORED_DB_DSN", "").strip()
    if not endpoint:
        raise RuntimeError("Restored RDS instance missing Endpoint.Address")
    if not conn_dsn:
        raise RuntimeError("HONUA_GATE_RESTORED_DB_DSN is required to query restored RDS feature rows")
    with psycopg.connect(conn_dsn, host=endpoint, port=port, sslmode="require", connect_timeout=20) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT ST_AsGeoJSON(geom)::jsonb, properties::jsonb FROM honua_data.features "
                "WHERE collection_id = %s ORDER BY id",
                (collection,),
            )
            rows = [{"geometry": geom, "properties": props} for geom, props in cur.fetchall()]
    return _canonical_features_digest(rows)


def _delete_restored(rds: Any, names: RestoreNames) -> None:
    rds.delete_db_instance(DBInstanceIdentifier=names.instance_id, SkipFinalSnapshot=True, DeleteAutomatedBackups=True)
    rds.get_waiter("db_instance_deleted").wait(DBInstanceIdentifier=names.instance_id)
    rds.delete_db_snapshot(DBSnapshotIdentifier=names.snapshot_id)


def run_rds_snapshot_restore(
    rds: Any,
    restore_spec: dict[str, str],
    verify_restored: Callable[[dict[str, Any], str], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Restore a snapshot, read the features back and delete both. A drill that fails leaves them to the cleanup."""
    db_id = restore_spec["dbId"]
    names = restore_names(db_id, restore_spec["stackName"])
    verifier = verify_restored or _default_restored_db_verifier
    rds.create_db_snapshot(DBInstanceIdentifier=db_id, DBSnapshotIdentifier=names.snapshot_id)
    rds.get_waiter("db_snapshot_completed").wait(DBSnapshotIdentifier=names.snapshot_id)
    started = time.monotonic()
    rds.restore_db_instance_from_db_snapshot(
        DBInstanceIdentifier=names.instance_id, DBSnapshotIdentifier=names.snapshot_id, PubliclyAccessible=False,
    )
    rds.get_waiter("db_instance_available").wait(DBInstanceIdentifier=names.instance_id)
    rto_seconds = round(time.monotonic() - started, 2)
    restored = rds.describe_db_instances(DBInstanceIdentifier=names.instance_id)["DBInstances"][0]
    if restored.get("DBInstanceStatus") != "available" or restored.get("Engine") != "postgres":
        raise RuntimeError("Restored RDS instance is not an available PostgreSQL instance")
    post_count, post_hash = verifier(restored, restore_spec.get("collection", DEFAULT_DRILL_COLLECTION))
    _delete_restored(rds, names)
    return {
        "snapshotId": names.snapshot_id,
        "restoredInstanceId": names.instance_id,
        "rtoSeconds": rto_seconds,
        "postRestoreFeatureCount": post_count,
        "postRestoreChecksum": post_hash,
    }


def _remove_leftover_restore(aws: Any, config: Any) -> list[str]:
    """Remove the restored database and snapshot an interrupted drill left; return what could not be removed."""
    stack = owned_run_stack(aws, config.stack_name, config.attempt_id)
    if stack is None:
        return []
    problems = []
    for db_id in database_instances(aws, stack["StackId"]):
        restored = restore_names(db_id, config.stack_name)
        for command in (
            ("delete-db-instance", "--db-instance-identifier", restored.instance_id,
             "--skip-final-snapshot", "--delete-automated-backups"),
            ("wait", "db-instance-deleted", "--db-instance-identifier", restored.instance_id),
            ("delete-db-snapshot", "--db-snapshot-identifier", restored.snapshot_id),
        ):
            try:
                aws("rds", *command)
            except (AwsCommandError, TimeoutError) as error:
                if getattr(error, "error_code", "") not in DATABASE_GONE_CODES:
                    problems.append(f"{restored.instance_id}: {error}")
    return problems


def cleanup_resources(config: Any) -> ReapReport:
    """Delete everything the drill left. A refused database call never keeps the stack from being deleted."""
    aws = gate_account(config)
    try:
        problems = _remove_leftover_restore(aws, config)
    except (AwsCommandError, TimeoutError) as error:
        problems = [f"the restored database could not be looked up: {error}"]
    report = tear_down(aws, (config.stack_name, config.attempt_id), _reaper_config(config))
    report.failed += [{"stack": config.stack_name, "reason": problem} for problem in problems]
    return report
