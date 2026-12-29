import assert from "node:assert/strict";
import test from "node:test";
import { resourceJson, toolOutput } from "./mcp_candidate_wire.mjs";
import { fixedNoticeToolResult, frameResourceResult, frameToolResult, halfFramedResourceResult,
  halfFramedToolResult } from "./mcp_result_frame_fixture.mjs";

const URI = "honua://jobs/gp-0123456789abcdef01234567";
const job = { jobId: "gp-0123456789abcdef01234567", status: "Running", resourceUri: URI };
const structured = () => ({ structuredContent: { ...job }, content: [{ type: "text", text: JSON.stringify(job) }] });
const textOnly = () => ({ content: [{ type: "text", text: JSON.stringify(job) }] });
const read = () => ({ contents: [{ uri: URI, mimeType: "application/json", text: JSON.stringify(job) }] });

test("tool output is the enclosed structured output in every accepted layout", () => {
  for (const layout of [(result) => result, frameToolResult, fixedNoticeToolResult]) {
    assert.deepEqual(toolOutput(layout(structured())), job);
    assert.deepEqual(toolOutput(layout(textOnly())), job);
  }
  assert.equal(toolOutput(null), null);
  assert.equal(toolOutput({ error: { code: -32602, message: "invalid" } }), null);
});

test("tool output refuses a half-framed result", () => {
  assert.throws(() => toolOutput(halfFramedToolResult(structured())), /framed/);
});

test("resource JSON is the one enclosed document in every accepted layout", () => {
  assert.deepEqual(resourceJson(read(), URI), job);
  assert.deepEqual(resourceJson(frameResourceResult(read(), URI), URI), job);
});

test("resource JSON refuses half frames, other documents and extra items", () => {
  assert.throws(() => resourceJson(halfFramedResourceResult(read(), URI), URI), /framed/);
  assert.throws(() => resourceJson(read(), `${URI}/results`), /one JSON document/);
  const doubled = read();
  doubled.contents.push(doubled.contents[0]);
  assert.throws(() => resourceJson(frameResourceResult(doubled, URI), URI), /one JSON document/);
  assert.throws(() => resourceJson(null, URI), /one JSON document/);
});
