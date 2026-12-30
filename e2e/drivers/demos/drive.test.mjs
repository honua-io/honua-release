// Unit tests for the S9 editing capability manifest parser (node --test; run by e2e/test_cloud.py).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readEditCapabilityManifest } from "./drive.mjs";

test("rejects non-2xx capability manifest responses with status and bounded snippet", async () => {
  const longBody = "gateway error ".repeat(40);
  const result = await readEditCapabilityManifest(new Response(longBody, { status: 500 }));
  assert.equal(result.ok, false);
  assert.equal(result.status, 500);
  assert.match(result.why, /HTTP 500/);
  assert.ok(result.snippet.length > 0 && result.snippet.length <= 200);
});

test("rejects malformed JSON from capability manifest", async () => {
  const result = await readEditCapabilityManifest(new Response("<html>bad gateway</html>", { status: 200 }));
  assert.equal(result.ok, false);
  assert.equal(result.status, 200);
  assert.match(result.why, /invalid JSON/i);
  assert.match(result.snippet, /bad gateway/);
});

test("rejects capability manifest JSON missing a capabilities array", async () => {
  const missing = await readEditCapabilityManifest(new Response(JSON.stringify({ version: 1 }), { status: 200 }));
  assert.equal(missing.ok, false);
  assert.match(missing.why, /capabilities/i);

  const nonArray = await readEditCapabilityManifest(new Response(JSON.stringify({ capabilities: {} }), { status: 200 }));
  assert.equal(nonArray.ok, false);
  assert.match(nonArray.why, /capabilities/i);
});

test("parses valid capability manifests with edit.features enabled, disabled, or absent", async () => {
  const enabled = await readEditCapabilityManifest(
    new Response(JSON.stringify({ capabilities: [{ id: "edit.features", available: true }] }), { status: 200 })
  );
  assert.equal(enabled.ok, true);
  assert.equal(enabled.advertised, true);
  assert.equal(enabled.editCap?.id, "edit.features");

  const disabled = await readEditCapabilityManifest(
    new Response(JSON.stringify({ capabilities: [{ id: "edit.features", available: false }] }), { status: 200 })
  );
  assert.equal(disabled.ok, true);
  assert.equal(disabled.advertised, false);

  const absent = await readEditCapabilityManifest(
    new Response(JSON.stringify({ capabilities: [{ id: "ogc.features", available: true }] }), { status: 200 })
  );
  assert.equal(absent.ok, true);
  assert.equal(absent.advertised, false);
  assert.equal(absent.editCap, null);
});
