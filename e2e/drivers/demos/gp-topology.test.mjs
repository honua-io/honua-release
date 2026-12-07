// Unit tests for the S9-demos-geoprocessing topology decision (node --test; run by e2e/test_cloud.py).
// The fake topology mirrors what harness/lib/common.sh reports for each cell.
import { test } from "node:test";
import assert from "node:assert/strict";
import { geoprocessingExpectation, processDetailFailure } from "./gp-topology.mjs";

const topology = (detected, mismatch = null) => ({
  topology: detected, declared: "postgresql", signal: "manifest:operations.proposals",
  deploymentEnvironment: "Production", reasonCode: null, mismatch,
});

test("an available or unconfirmed durable control plane keeps the full live-execution expectation", () => {
  assert.equal(geoprocessingExpectation(topology("available")).mode, "live");
  assert.equal(geoprocessingExpectation(topology("unknown")).mode, "live");
  assert.equal(geoprocessingExpectation(null).mode, "live");
});

test("a server that reports an unavailable durable control plane is a mismatch", () => {
  const unavailable = geoprocessingExpectation(topology("unavailable",
    "PostgreSQL cell reports an unavailable durable control plane (manifest:operations.proposals: disabled-by-configuration)"));
  assert.equal(unavailable.mode, "mismatch");
  assert.match(unavailable.why, /^topology: PostgreSQL cell reports an unavailable durable control plane/);
});

test("a process description the page could not load is named, not waited out", () => {
  assert.equal(processDetailFailure("GET /ogc/processes/processes/generalization.simplify-layer"), null);
  assert.equal(processDetailFailure("Loading…"), null);
  assert.equal(processDetailFailure(""), null);
  assert.equal(processDetailFailure(undefined), null);
  assert.equal(
    processDetailFailure("Could not load schema: Failed to fetch"),
    'the page could not load the process description: "Could not load schema: Failed to fetch"');
  assert.match(processDetailFailure("Could not load schema: process detail 500"), /process detail 500/);
});
