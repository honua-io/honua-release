"""Independent owned PostgreSQL health and job queue observations.

These are live probes, not persisted health snapshots. Only the explicitly owned
loopback certification database is contacted; private credentials are not retained.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_ingest_publish_state import database_query, IDENTITY_SQL
from mcp_map_package_validation import strict_json
from mcp_render_validation import inspect_candidate
from mcp_style_state import restart

DATABASE_SQL = "SELECT json_build_object('database',current_database(),'user',current_user,'probe',1,'postgis',postgis_version(),'area',(SELECT json_agg(row_to_json(r) ORDER BY gid) FROM (SELECT gid,name,ARRAY[ST_XMin(Box2D(geom)),ST_YMin(Box2D(geom)),ST_XMax(Box2D(geom)),ST_YMax(Box2D(geom))] AS envelope,ST_SRID(geom) AS srid,ST_GeometryType(geom) AS \"geometryType\" FROM honua_data.sdkreg_area) r))::text;"


MAX_JOBS = 10000
STATES = ("Queued", "Provisioning", "Running", "Succeeded", "Failed", "Cancelled")
# Every durable job row, read in one snapshot. The version, status column and
# record together identify a change, so a hash change exposes any job transition.
QUEUE_SQL = ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; "
             "SELECT COALESCE(json_agg(json_build_object('jobId',operation_id,'status',status,'backend',backend,"
             "'sha256','sha256:'||encode(sha256(convert_to(version::text||':'||status||':'||record::text,'UTF8')),'hex')) "
             "ORDER BY operation_id),'[]'::json)::text FROM (SELECT * FROM honua.execution_jobs ORDER BY operation_id LIMIT "
             + str(MAX_JOBS + 1) + ") jobs;")


def queue_census(password, *, sql=database_query):
    rows = strict_json(sql(QUEUE_SQL, password))
    if not isinstance(rows, list) or len(rows) > MAX_JOBS:
        raise ValueError("actual bounded job store census missing")
    jobs = []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"jobId", "status", "backend", "sha256"}
                or not isinstance(row["jobId"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", row["jobId"])
                or row["status"] not in STATES):
            raise ValueError("actual job store census row malformed")
        jobs.append({**row, "status": STATES.index(row["status"])})
    return jobs


def observe(*, password, sql=database_query):
    started = datetime.now(timezone.utc).isoformat()
    clock = time.monotonic()
    identity = strict_json(sql(IDENTITY_SQL, password))
    database = strict_json(sql(DATABASE_SQL, password))
    elapsed = (time.monotonic() - clock) * 1000
    jobs = queue_census(password, sql=sql)
    return {"schema": "honua.mcp-ops-health-observation/v2", "startedAt": started,
            "completedAt": datetime.now(timezone.utc).isoformat(), "databaseIdentity": identity,
            "database": database, "databaseProbeDurationMs": elapsed, "jobs": jobs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-source-sha", required=True); parser.add_argument("--candidate-image", required=True)
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--owned-disposable-candidate", action="store_true", required=True)
    args = parser.parse_args()
    try:
        before = inspect_candidate(args.candidate_source_sha, args.candidate_image)
        if args.restart:
            value = restart({"candidateSourceSha": args.candidate_source_sha, "candidateImage": args.candidate_image}, before)
        else:
            value = observe(password=os.environ.get("HONUA_CERT_DB_PASSWORD"))
            if inspect_candidate(args.candidate_source_sha, args.candidate_image) != before:
                raise ValueError("candidate changed during independent health observation")
        print(json.dumps(value, allow_nan=False)); return 0
    except (ValueError, TypeError, KeyError, AttributeError, OSError, subprocess.SubprocessError):
        print("owned independent live health observation refused", file=sys.stderr); return 1


if __name__ == "__main__":
    raise SystemExit(main())
