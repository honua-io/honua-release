"""Schema and end-to-end receipt tests for control-plane-roster failures."""
from __future__ import annotations

import copy
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import jsonschema
import yaml

HERE = Path(__file__).parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import test_run  # noqa: E402


def _write_drifted_roster_pair(directory: Path) -> tuple[Path, Path]:
    rest = copy.deepcopy(test_run.RosterTests.REST)
    mcp = copy.deepcopy(test_run.RosterTests.MCP)
    mcp["operations"].pop()
    rest_path = directory / "rest.json"
    mcp_path = directory / "mcp.json"
    rest_path.write_text(json.dumps(rest))
    mcp_path.write_text(json.dumps(mcp))
    return rest_path, mcp_path


class RosterFailureReceiptTests(unittest.TestCase):
    def test_roster_failure_schema_rejects_invalid_failure_shapes(self):
        roster_fail = test_run.build(roster={"status": "fail", "problems": ["drift"]})
        cases = (
            ("zero stage number", lambda r: r["failure"].update(number=0)),
            (
                "numbered stage with null number",
                lambda r: r["failure"].update(
                    number=None, stage="setup-discovery", check="1.2-readiness"
                ),
            ),
            ("roster stage with stage number", lambda r: r["failure"].update(number=1)),
            (
                "roster failure when roster did not fail",
                lambda r: r["roster"].update(status="blocked"),
            ),
            (
                "roster failure when receipt status is blocked",
                lambda r: r.update(status="blocked"),
            ),
        )
        for name, mutate in cases:
            candidate = copy.deepcopy(roster_fail)
            mutate(candidate)
            with self.subTest(name), self.assertRaises(jsonschema.ValidationError):
                test_run.gate.validate_receipt(candidate, HERE / "receipt.schema.json")

    def test_main_writes_valid_receipt_on_roster_failure(self):
        manifest = yaml.safe_load((test_run.gate.ROOT / "platform-manifest.yaml").read_text())
        server_sha = manifest["components"]["honua-server"]["sha"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            rest_path, mcp_path = _write_drifted_roster_pair(tmp_dir)
            out_path = tmp_dir / "receipt.json"
            argv = [
                "run.py",
                "--mode",
                "build",
                "--rest-roster",
                str(rest_path),
                "--mcp-roster",
                str(mcp_path),
                "--roster-source-sha",
                server_sha,
                "--output",
                str(out_path),
                "--evidence-uri",
                "test://roster-fail",
            ]
            stderr = io.StringIO()
            with mock.patch.object(sys, "argv", argv), mock.patch(
                "sys.stdout", io.StringIO()
            ), mock.patch("sys.stderr", stderr):
                rc = test_run.gate.main()
            self.assertEqual(rc, 1)
            saved = json.loads(out_path.read_text())
            test_run.gate.validate_receipt(saved, HERE / "receipt.schema.json")
            self.assertEqual(saved["status"], "fail")
            self.assertEqual(saved["roster"]["status"], "fail")
            self.assertTrue(saved["roster"]["problems"])
            self.assertIsNone(saved["failure"]["number"])
            self.assertEqual(saved["failure"]["stage"], "control-plane-roster")
            self.assertIn("FAILED at control-plane-roster:", stderr.getvalue())
            self.assertNotIn("stage 0", stderr.getvalue())
            self.assertNotIn("stage None", stderr.getvalue())

    def test_cloud_journey_writes_valid_receipt_on_roster_failure(self):
        import cloud_journey as cj

        server_sha = cj.manifest()["components"]["honua-server"]["sha"]
        with tempfile.TemporaryDirectory(dir=test_run.gate.ROOT / "e2e") as tmp:
            tmp_dir = Path(tmp)
            rest_path, mcp_path = _write_drifted_roster_pair(tmp_dir)
            env = {
                "HONUA_CLOUD_REST_ROSTER": str(rest_path),
                "HONUA_CLOUD_MCP_ROSTER": str(mcp_path),
                "HONUA_CLOUD_ROSTER_SOURCE_SHA": server_sha,
                "GITHUB_RUN_ID": "test-run",
                "GITHUB_RUN_ATTEMPT": "1",
            }
            with mock.patch.object(cj, "EVIDENCE", tmp_dir / "evidence"), mock.patch.dict(
                os.environ, env, clear=False
            ):
                record = cj.attempt("aws-ecs/postgresql", 1, None, "secret-admin-key")
                receipt = json.loads((test_run.gate.ROOT / "e2e" / record["receipt"]).read_text())
                self.assertEqual(receipt["status"], "fail")
                self.assertIsNone(receipt["failure"]["number"])
                self.assertEqual(receipt["failure"]["stage"], "control-plane-roster")
                self.assertEqual(record["failureAttribution"], "infrastructure")
                self.assertFalse(
                    cj.validate_attempt(
                        record,
                        receipt,
                        "aws-ecs/postgresql",
                        run_id="test-run",
                        run_attempt="1",
                    )
                )
                self.assertFalse(
                    cj.qualify_attempt(
                        record,
                        receipt,
                        "aws-ecs/postgresql",
                        run_id="test-run",
                        run_attempt="1",
                    )
                )


if __name__ == "__main__":
    unittest.main()
