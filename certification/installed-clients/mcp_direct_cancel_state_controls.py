"""Offline independent job-store projection controls, never candidate evidence."""
from __future__ import annotations

import copy
from datetime import datetime, timezone
import hashlib
import json
import unittest

from mcp_direct_cancel_state import observe


class DirectCancelStateControls(unittest.TestCase):
    def setUp(self):
        self.plan = "mcp-direct-cancel-0123456789abcdef01234567"
        self.job = "gp-" + "1" * 24
        self.actor = "apikey:api-key:11111111-1111-4111-8111-111111111111"
        self.runtime = {"running": True, "candidateSourceSha": "1" * 40,
                        "imageReference": "ghcr.io/honua-io/honua-server@sha256:" + "2" * 64}
        self.record = {"operationId": self.job, "status": 2,
                       "createdAt": "2026-10-20T00:00:00Z", "updatedAt": "2026-10-20T00:00:01Z",
                       "completedAt": None, "artifactReferences": [], "committedEffectReferences": [],
                       "audit": {"requestedBy": self.actor, "tenantId": None, "idempotencyKey": self.plan,
                                 "submitterSecurityContext": {"tenantId": "public", "principalId": self.actor,
                                                              "ownerActorId": self.actor,
                                                              "workspaceOwnerId": self.actor.removeprefix("apikey:api-key:")}},
                       "spec": {"parameters": {"honua.geoprocessing.plan_id": self.plan,
                                               "honua.geoprocessing.process_definitions": "analytics.buffer-aggregate-managed"}}}

    def call(self, record=None, *, observed=None):
        record = copy.deepcopy(self.record if record is None else record)
        raw = json.dumps(record).encode()
        census = {"schema": "honua.mcp-execution-persisted/v1", "jobs": [
            {"jobId": self.job, "sha256": "sha256:" + hashlib.sha256(raw).hexdigest(), "binding": {}}],
            "results": []}
        read = lambda families: [[b"jobs", self.job.encode(), raw]] if families == ("jobs",) else []
        inspected = observed if observed is not None else self.runtime
        return observe(self.plan, self.job, "1" * 40, self.runtime["imageReference"],
                       read=read, census=lambda _: census, inspect=lambda *args: inspected,
                       clock=lambda: datetime(2026, 10, 20, tzinfo=timezone.utc))

    def test_original_job_hash_actor_plan_and_status_are_projected(self):
        value = self.call()
        self.assertEqual(value["job"]["requestedBy"], self.actor)
        self.assertEqual(value["job"]["planId"], self.plan)
        self.assertEqual(value["job"]["status"], 2)
        self.assertEqual(value["job"]["artifactReferences"], [])

    def test_only_the_servers_lowercase_canonical_api_key_actor_is_accepted(self):
        # honua-server CanonicalSecurityActor.NormalizeScheme lower-cases the scheme, so a
        # managed key's durable owner is apikey:api-key:<id> (observed on 8cb074f7).
        actor = "ApiKey:api-key:11111111-1111-4111-8111-111111111111"
        record = copy.deepcopy(self.record)
        record["audit"]["requestedBy"] = actor
        record["audit"]["submitterSecurityContext"].update(principalId=actor, ownerActorId=actor)
        with self.assertRaises(ValueError): self.call(record)
        self.assertEqual(self.call()["job"]["requestedBy"], self.actor)

    def test_mismatched_plan_actor_status_or_missing_record_refuse(self):
        for key, replacement in (("operationId", self.job + "x"), ("status", "Running")):
            record = copy.deepcopy(self.record); record[key] = replacement
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.call(record)
        for path, replacement in (("requestedBy", "other"), ("idempotencyKey", 4)):
            record = copy.deepcopy(self.record); record["audit"][path] = replacement
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.call(record)
        record = copy.deepcopy(self.record); record["spec"]["parameters"]["honua.geoprocessing.plan_id"] = "other"
        with self.assertRaises(ValueError): self.call(record)
        for field, replacement in (("tenantId", None), ("principalId", "other"),
                                   ("ownerActorId", "other"), ("workspaceOwnerId", "other")):
            record = copy.deepcopy(self.record)
            record["audit"]["submitterSecurityContext"][field] = replacement
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.call(record)
        record = copy.deepcopy(self.record); record["audit"]["tenantId"] = "other"
        with self.assertRaises(ValueError): self.call(record)

    def test_runtime_identity_must_be_stable(self):
        changed = dict(self.runtime, candidateSourceSha="f" * 40)
        with self.assertRaises(ValueError):
            self.call(observed=changed)


if __name__ == "__main__":
    unittest.main()
