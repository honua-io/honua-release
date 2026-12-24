"""The STAC check passes only on a finished validation; every output below was printed by stac-api-validator 0.6.8."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

import stac_validator_report as report

ROOT = Path(__file__).resolve().parents[1]
FINISHED = """INFO:stac_api_validator.validations:Validating STAC API - Core conformance class.
INFO:stac_api_validator.validations:Validating STAC API - Collections conformance class.
Warnings:
- [Collections] : GET http://localhost:8080/stac/collections/1 has these stac-check recommendations: A STAC collection should contain a summaries field,
Errors: none
"""
REFUSED = """CRITICAL:stac_api_validator.validations:Collections configured for validation, but `--collection` parameter not specified
Warnings: none
Errors: none
"""
CRASHED = """Failed.
Error http://localhost:8080/stac: <class 'requests.exceptions.ConnectionError'> HTTPConnectionPool: Max retries exceeded Traceback (most recent call last):
  File "/site-packages/urllib3/connection.py", line 252, in _new_conn
requests.exceptions.ConnectionError: HTTPConnectionPool: Max retries exceeded
"""
FOUND_ERRORS = """Warnings: none
Errors:
- [Core] : GET http://localhost:8080/stac params=None body=None content-type header is application/octet-stream instead of 'application/json'
"""


def reported(output, tmp_path):
    (tmp_path / "raw.txt").write_text(output, encoding="utf-8")
    (tmp_path / "conformance.json").write_text('{"conformsTo": ["core"]}', encoding="utf-8")
    assert report.main(["--validator-output", str(tmp_path / "raw.txt"), "--conformance", str(tmp_path / "conformance.json"),
                        "--out", str(tmp_path / "stac.json")]) == 0
    return json.loads((tmp_path / "stac.json").read_text(encoding="utf-8"))


def test_a_finished_validation_without_errors_passes(tmp_path):
    assert reported(FINISHED, tmp_path) == {"conformsTo": ["core"], "errors": []}


@pytest.mark.parametrize("output,named", [
    (CRASHED, "stopped before its verdict: Failed. Error http://localhost:8080/stac"),
    (REFUSED, "`--collection` parameter not specified"),
    (FOUND_ERRORS, "[Core] : GET http://localhost:8080/stac"),
    (FINISHED.replace("Errors: none\n", ""), "stopped before its verdict"),
    (FINISHED.replace("Errors: none", "Errors:"), "stopped before its verdict"),
    ("", "it printed nothing"),
])
def test_a_crash_a_refusal_or_an_error_fails(output, named, tmp_path):
    errors = reported(output, tmp_path)["errors"]
    assert len(errors) == 1 and named in errors[0]


def stac_step():
    job = yaml.safe_load((ROOT / ".github/workflows/certification.yml").read_text(encoding="utf-8"))["jobs"]["conformance-ogc-stac"]
    return next(step["run"] for step in job["steps"] if step.get("id") == "stac")


@pytest.mark.parametrize("output,code,named", [(FOUND_ERRORS, 1, "content-type header"), (CRASHED, 0, "stopped before its verdict")])
def test_the_step_keeps_what_the_validator_found_whatever_its_exit_code(tmp_path, output, code, named):
    """The runner starts the step with `bash -e`; the validator exits 1 when it finds errors."""
    commands = {"e2e/harness/boot.sh": "true", "e2e/harness/seed/seed.sh": "true",
                "bin/curl": """echo '{"collections": [{"id": "parcels"}], "conformsTo": ["core"]}'""",
                "bin/stac-api-validator": f"cat {tmp_path}/printed; exit {code}"}
    for name, body in commands.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
        path.chmod(0o755)
    (tmp_path / "printed").write_text(output, encoding="utf-8")
    (tmp_path / "_conformance").mkdir()
    (tmp_path / "tools").symlink_to(ROOT / "tools")
    environment = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{Path(sys.executable).parent}:{os.environ['PATH']}"}
    subprocess.run(["bash", "-e", "-c", stac_step()], cwd=tmp_path, env=environment, check=False, timeout=60)
    error, = json.loads((tmp_path / "_conformance/stac.json").read_text(encoding="utf-8"))["errors"]
    assert named in error


def test_the_gate_seeds_a_collection_and_judges_the_validators_own_output():
    script = stac_step()
    order = ["boot.sh up", "seed/seed.sh", "--collection", "stac-api-validator \"", "tools/stac_validator_report.py"]
    assert sorted(order, key=script.index) == order
    assert re.search(r'stac-api-validator "\$\{ARGS\[@\]\}" > _conformance/stac-raw\.txt \|\| true$', script, re.M)
