"""Independent bounded atomic job/result census of an owned candidate's PostgreSQL stores."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_execute_plan_validation import scenario, snapshot_output, PREFIX
from mcp_map_package_validation import strict_json
from mcp_render_validation import inspect_candidate
from mcp_style_state import restart

STATUS_CODES = ("Queued", "Provisioning", "Running", "Succeeded", "Failed", "Cancelled")
MAX_ROWS = 10000
MAX_BYTES = 8 * 1024 * 1024
JOB_RECORD = ("jsonb_set(record::jsonb,'{status}',to_jsonb(array_position(ARRAY['"
              + "','".join(STATUS_CODES) + "'],status)-1))")
# Each family is one PostgreSQL store table. The status column overrides the
# record's copy, exactly as the candidate's own job reader does.
STORE_TABLES = {
    "jobs": ("operation_id", JOB_RECORD, "honua.execution_jobs"),
    "results": ("job_id", "package", "honua.geoprocessing_result_packages"),
    "workflows": ("run_id", "record", "honua.workflow_runs"),
    "definitions": ("workflow_id", "record", "honua.workflow_definitions"),
    "proposals": ("proposal_id", "record", "honua.operation_proposals"),
    "operations": ("operation_instance_id", "record", "honua.operation_instances"),
}


def census_query(families):
    if not families or any(family not in STORE_TABLES for family in families):
        raise ValueError("store census family is not owned")
    selects = " UNION ALL ".join(
        f"SELECT '{family}' AS family,{STORE_TABLES[family][0]}::text AS id,"
        f"{STORE_TABLES[family][1]}::text AS raw FROM {STORE_TABLES[family][2]}" for family in families)
    # One REPEATABLE READ snapshot: records and results come from the same instant.
    return ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
            "SELECT COALESCE(json_agg(json_build_array(family,id,raw) ORDER BY family,id),'[]'::json)::text FROM ("
            + selects + ") entries;")


def owned_database(query):
    from mcp_ingest_publish_state import database_query
    return database_query(query, os.environ.get("HONUA_CERT_DB_PASSWORD"))


def read_store(families=("jobs", "results"), *, sql=owned_database):
    rows = strict_json(sql(census_query(families)))
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError("owned store census bound exceeded")
    if any(not isinstance(row, list) or len(row) != 3 or not all(isinstance(value, str) for value in row) for row in rows):
        raise ValueError("owned store census row malformed")
    if sum(len(row[2]) for row in rows) > MAX_BYTES:
        raise ValueError("owned store census bytes exceeded")
    return [[value.encode() for value in row] for row in rows]


def snapshot(owned_plan_id, *, execute=read_store):
    rows = execute(("jobs", "results"))
    if not isinstance(rows, list) or len(rows) > 10000:
        raise ValueError("independent job census missing")
    observed = {"schema": "honua.mcp-execution-persisted/v1", "jobs": [], "results": []}
    owned_jobs = set()
    rows = sorted(rows, key=lambda row: row[0] if isinstance(row, list) and row else b"")
    for row in rows:
        if not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, bytes) for v in row):
            raise ValueError("store census malformed")
        family, identifier = row[0].decode(), row[1].decode()
        if family not in ("jobs", "results") or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", identifier):
            raise ValueError("store census identity malformed")
        value = strict_json(row[2])
        if not isinstance(value, dict):
            raise ValueError("durable record malformed")
        if family == "jobs":
            if value.get("operationId") != identifier:
                raise ValueError("job key and durable identity differ")
            parameters = value.get("spec", {}).get("parameters")
            audit = value.get("audit")
            if not isinstance(parameters, dict) or not isinstance(audit, dict):
                raise ValueError("job spec/audit missing")
            binding = {k: value.get(k) for k in ("operationId", "status", "createdAt")}
            binding.update(idempotencyKey=audit.get("idempotencyKey"), parameters={k: v for k, v in parameters.items() if k.startswith(PREFIX)})
            if parameters.get(PREFIX+"plan_id") == owned_plan_id:
                owned_jobs.add(identifier)
            else:
                binding = {}
        else:
            # Keep only public result fields; raw record bytes are independently
            # hashed to detect changes in fields not projected into MCP results.
            binding = {k: value.get(k) for k in ("resultPackageId", "status", "artifacts", "errors")} if identifier in owned_jobs else {}
        observed[family].append({"jobId": identifier, "sha256": "sha256:"+hashlib.sha256(row[2]).hexdigest(), "binding": binding})
    for family in ("jobs", "results"):
        observed[family].sort(key=lambda row: row["jobId"])
    snapshot_output(observed)
    return observed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True); parser.add_argument("--bootstrap", type=Path, required=True)
    parser.add_argument("--observations", type=Path, required=True)
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--owned-disposable-candidate", action="store_true", required=True)
    args = parser.parse_args()
    try:
        observed = strict_json(args.observations.read_bytes())
        authored = scenario(args.fixture.read_bytes(), strict_json(args.bootstrap.read_bytes()), observed["nonce"], observed["canonicalClient"])
        runtime = inspect_candidate(authored["candidateSourceSha"], authored["candidateImage"])
        if runtime != (observed.get("runtimeRestarted") or observed["runtimeBefore"]):
            raise ValueError("execution candidate changed before independent state observation")
        value = restart(authored, runtime) if args.restart else snapshot(authored["arguments"]["plan"]["planId"])
        print(json.dumps(value, allow_nan=False)); return 0
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        print("owned execution state/restart refused", file=sys.stderr); return 1


if __name__ == "__main__":
    raise SystemExit(main())
