"""Direct fail-closed tests for tools/check_trivy_exceptions.sh."""

import json
from pathlib import Path
import subprocess

SCRIPT = Path(__file__).with_name("check_trivy_exceptions.sh")
FULL_STATEMENT = (
    "Reason: build-only test fixture. "
    "Owner: platform. "
    "Review: 2027-01-31. "
    "Follow-up: #100"
)


def _run_ledger(tmp_path: Path, payload: object) -> subprocess.CompletedProcess[str]:
    ledger = tmp_path / "trivyignore.json"
    ledger.write_text(json.dumps(payload), encoding="utf-8")
    return subprocess.run([str(SCRIPT), str(ledger)], capture_output=True, text=True, check=False)


def test_accepts_exact_path_with_all_required_statement_fields(tmp_path: Path):
    res = _run_ledger(tmp_path, {
        "misconfigurations": [{
            "id": "AVD-AWS-0001",
            "paths": ["terraform/example/main.tf"],
            "statement": FULL_STATEMENT,
        }]
    })
    assert res.returncode == 0, res.stderr
    assert "| AVD-AWS-0001 | `terraform/example/main.tf` |" in res.stdout


def test_missing_argument_exits_non_zero():
    res = subprocess.run([str(SCRIPT)], capture_output=True, text=True, check=False)
    assert res.returncode != 0


def test_rejects_empty_ledger_bad_paths_and_missing_fields(tmp_path: Path):
    cases = [
        ("empty_object", {}),
        ("empty_list", {"misconfigurations": []}),
        ("multiple_paths", {"misconfigurations": [{"id": "A", "paths": ["a.tf", "b.tf"], "statement": FULL_STATEMENT}]}),
        ("wildcard_path", {"misconfigurations": [{"id": "A", "paths": ["terraform/*.tf"], "statement": FULL_STATEMENT}]}),
        ("bracket_path", {"misconfigurations": [{"id": "A", "paths": ["a[0].tf"], "statement": FULL_STATEMENT}]}),
        ("empty_path", {"misconfigurations": [{"id": "A", "paths": [""], "statement": FULL_STATEMENT}]}),
        ("dir_path", {"misconfigurations": [{"id": "A", "paths": ["terraform/"], "statement": FULL_STATEMENT}]}),
        ("missing_reason", {"misconfigurations": [{"id": "A", "paths": ["a.tf"], "statement": "Owner: p. Review: 2027-01. Follow-up: #1"}]}),
        ("missing_owner", {"misconfigurations": [{"id": "A", "paths": ["a.tf"], "statement": "Reason: r. Review: 2027-01. Follow-up: #1"}]}),
        ("missing_review", {"misconfigurations": [{"id": "A", "paths": ["a.tf"], "statement": "Reason: r. Owner: p. Follow-up: #1"}]}),
        ("missing_followup", {"misconfigurations": [{"id": "A", "paths": ["a.tf"], "statement": "Reason: r. Owner: p. Review: 2027-01."}]}),
    ]
    for label, payload in cases:
        res = _run_ledger(tmp_path, payload)
        assert res.returncode != 0, f"{label} unexpectedly passed: {res.stdout}"
