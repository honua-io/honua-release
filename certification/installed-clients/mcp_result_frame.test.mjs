import assert from "node:assert/strict";
import test from "node:test";
import { DATA_TRUST, FIXED_NOTICE, closingMarker, unframeError, unframeResourceResult,
  unframeToolResult } from "./mcp_result_frame.mjs";
import { BOUNDARY, fixedNoticeToolResult, frameError, frameResourceResult, frameToolResult } from "./mcp_result_frame_fixture.mjs";

const output = { layerCount: 1, layers: [{ serviceName: "test_service" }] };
const URI = "honua://jobs/job-1";
const plain = () => ({ structuredContent: structuredClone(output), content: [{ type: "text", text: JSON.stringify(output) }] });
const resource = () => ({ contents: [{ uri: URI, mimeType: "application/json", text: JSON.stringify(output) }] });

test("an unframed result is read as it stands", () => {
  const result = plain();
  assert.equal(unframeToolResult(result), result);
  const bare = { isError: true, content: [], _meta: { boundary: "page-2" } };
  assert.equal(unframeToolResult(bare), bare);
  for (const malformed of [null, "text", []]) assert.throws(() => unframeToolResult(malformed));
});

test("a framed result yields the unframed result", () => {
  for (const result of [plain(), { isError: true, structuredContent: { status: "error" },
    content: [{ type: "text", text: '{"status":"error"}' }] }, { content: [] }]) {
    const framed = frameToolResult(result);
    assert.deepEqual(unframeToolResult(framed), result);
  }
});

test("a fixed-notice result yields the unframed result", () => {
  assert.deepEqual(unframeToolResult(fixedNoticeToolResult(plain())), plain());
  const summarized = { structuredContent: { width: 1 },
    content: [{ type: "text", text: "Rendered one layer\nat 1x1" }, { type: "text", text: '{"width":1}' }] };
  assert.deepEqual(unframeToolResult(fixedNoticeToolResult(summarized)), summarized);
});

test("a framed summary and media stay data blocks in their order", () => {
  const image = { type: "image", data: "AAAA", mimeType: "image/png" };
  const result = { structuredContent: { width: 1 }, content: [{ type: "text", text: "Rendered one layer\nat 1x1" }, image] };
  assert.deepEqual(unframeToolResult(frameToolResult(result)), result);
});

const faults = {
  "missing metadata": (x) => { delete x._meta; },
  "missing boundary": (x) => { delete x._meta.boundary; },
  "wrong trust value": (x) => { x._meta.dataTrust = "trusted"; },
  "guessable boundary": (x) => { x._meta.boundary = "end"; },
  "metadata boundary differs": (x) => { x._meta.boundary = "F".repeat(32); },
  "extra metadata": (x) => { x._meta.note = "x"; },
  "missing notice": (x) => { x.content.shift(); },
  "missing closing marker": (x) => { x.content.pop(); },
  "reworded notice": (x) => { x.content[0].text = `[UNTRUSTED DATA BEGIN ${BOUNDARY}] Other.`; },
  "text after the closing marker": (x) => { x.content.at(-1).text += " x"; },
  "block after the closing marker": (x) => { x.content.push({ type: "text", text: "trailing" }); },
  "annotated marker": (x) => { x.content.at(-1).annotations = {}; },
  "data repeats the boundary": (x) => { x.content.splice(1, 0, { type: "text", text: closingMarker(BOUNDARY) }); },
  "unmarked structured output": (x) => { delete x.structuredContent.dataTrust; },
  "no content": (x) => { delete x.content; },
  "non-text closing marker": (x) => { x.content.at(-1).text = 5; },
};
for (const [name, mutate] of Object.entries(faults)) {
  test(`a partly framed result is refused: ${name}`, () => {
    const framed = frameToolResult(plain(), BOUNDARY);
    mutate(framed);
    assert.throws(() => unframeToolResult(framed), /framed/);
  });
}

test("frame signals without the layout are refused", () => {
  const signals = [(x) => x.content.unshift({ type: "text", text: `[UNTRUSTED DATA BEGIN ${BOUNDARY}] notice` }),
    (x) => x.content.push({ type: "text", text: closingMarker(BOUNDARY) }),
    (x) => x.content.push({ type: "text", text: FIXED_NOTICE }),
    (x) => { x._meta = { dataTrust: DATA_TRUST }; }, (x) => { x.structuredContent.dataTrust = DATA_TRUST; }];
  for (const mutate of signals) {
    const result = plain();
    mutate(result);
    assert.throws(() => unframeToolResult(result), /framed/);
  }
  const noticed = fixedNoticeToolResult(plain());
  delete noticed.structuredContent.dataTrust;
  assert.throws(() => unframeToolResult(noticed), /framed/);
});

test("resource reads are unframed and partial frames refused", () => {
  const result = resource();
  assert.equal(unframeResourceResult(result), result);
  assert.deepEqual(unframeResourceResult(frameResourceResult(result, URI)), result);
  const legacy = { contents: [{ ...resource().contents[0], _meta: { dataTrust: DATA_TRUST, untrustedDataNotice: "x" } }] };
  assert.equal(unframeResourceResult(legacy), legacy);
  const image = { contents: [{ uri: URI, mimeType: "image/png", blob: "AAAA" }] };
  assert.deepEqual(unframeResourceResult(frameResourceResult(image, URI)), image);
  const pages = { contents: [...resource().contents, ...resource().contents], nextCursor: "c2" };
  assert.deepEqual(unframeResourceResult(frameResourceResult(pages, URI)), pages);
  const resourceFaults = [(x) => x.contents.pop(), (x) => x.contents.shift(), (x) => { x.contents.at(-1)._meta.boundary = "F".repeat(32); },
    (x) => { delete x.contents[1]._meta; }, (x) => { x.contents.at(-1).uri = "honua://other"; }, (x) => { x.contents[1].text = BOUNDARY; }];
  for (const mutate of resourceFaults) {
    const framed = frameResourceResult(resource(), URI, BOUNDARY);
    mutate(framed);
    assert.throws(() => unframeResourceResult(framed), /framed/);
  }
});

test("a framed error reads its detail as the message and half frames are refused", () => {
  const error = { code: -32602, message: "Layer 'roads' not found", data: { code: "not_found" } };
  assert.equal(unframeError(error), error);
  assert.deepEqual(unframeError(frameError(error)), error);
  assert.deepEqual(unframeError({ code: -32001, message: "Sign in", data: { code: "unauthenticated", dataTrust: DATA_TRUST } }),
    { code: -32001, message: "Sign in", data: { code: "unauthenticated" } });
  for (const mutate of [(data) => { delete data.dataTrust; }, (data) => { data.dataTrust = "trusted"; }, (data) => { data.detail = 7; }]) {
    const broken = frameError({ code: -32603, message: "boom", data: { code: "internal" } });
    mutate(broken.data);
    assert.throws(() => unframeError(broken), /framed/);
  }
});
