"""The release evidence fields emitted by a successful managed PostgreSQL job."""
import re

MANAGED_POSTGRES_CELLS = ("aws-ecs/postgresql", "aws-serverless/postgresql")


def validated_job_proof(value):
    """Return only the fields promotion can retain from a verified job result."""
    if not isinstance(value, dict):
        return None
    job_id, digest = value.get("jobId"), value.get("outputSha256")
    if (value.get("store") != "postgresql" or value.get("terminalState") != "succeeded"
            or not isinstance(job_id, str) or not job_id.strip()
            or not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
        return None
    return {"store": "postgresql", "jobId": job_id, "terminalState": "succeeded", "outputSha256": digest}
