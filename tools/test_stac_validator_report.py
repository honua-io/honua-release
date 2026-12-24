"""The STAC check passes only on a finished validation; every output below was printed by stac-api-validator 0.6.8."""
import json
from pathlib import Path
import re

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


def test_the_gate_seeds_a_collection_and_judges_the_validators_own_output():
    job = yaml.safe_load((ROOT / ".github/workflows/certification.yml").read_text(encoding="utf-8"))["jobs"]["conformance-ogc-stac"]
    script = next(step["run"] for step in job["steps"] if step.get("id") == "stac")
    order = ["boot.sh up", "seed/seed.sh", "--collection", "stac-api-validator \"", "tools/stac_validator_report.py"]
    assert sorted(order, key=script.index) == order
    assert re.search(r'stac-api-validator "\$\{ARGS\[@\]\}" > _conformance/stac-raw\.txt$', script, re.M)
