"""Offline vectors for the shared MCP result unframing rules."""
from __future__ import annotations

import copy
import json
import unittest

import mcp_result_frame as frame
from mcp_result_frame_fixture import (BOUNDARY, fixed_notice_tool_result, frame_error, frame_resource_result,
                                      frame_tool_result)

OUTPUT = {"layerCount": 1, "layers": [{"serviceName": "test_service"}]}
URI = "honua://jobs/job-1"


def plain():
    return {"structuredContent": copy.deepcopy(OUTPUT), "content": [{"type": "text", "text": json.dumps(OUTPUT, separators=(",", ":"))}]}


def resource():
    return {"contents": [{"uri": URI, "mimeType": "application/json", "text": json.dumps(OUTPUT)}]}


class ToolResultControls(unittest.TestCase):
    def test_unframed_result_is_read_as_it_stands(self):
        result = plain()
        self.assertIs(frame.unframe_tool_result(result), result)
        bare = {"isError": True, "content": [], "_meta": {"boundary": "page-2"}}
        self.assertIs(frame.unframe_tool_result(bare), bare)
        for malformed in (None, "text", []):
            with self.assertRaises(frame.FrameError):
                frame.unframe_tool_result(malformed)

    def test_framed_result_yields_the_unframed_result(self):
        for result in (plain(), {"isError": True, "structuredContent": {"status": "error"}, "content": [
                {"type": "text", "text": '{"status":"error"}'}]}, {"content": []}):
            with self.subTest(result=result):
                framed = frame_tool_result(result)
                self.assertEqual(frame.unframe_tool_result(framed), result)

    def test_fixed_notice_result_yields_the_unframed_result(self):
        result = plain()
        self.assertEqual(frame.unframe_tool_result(fixed_notice_tool_result(result)), result)
        summarized = {"structuredContent": {"width": 1}, "content": [{"type": "text", "text": "Rendered one layer\nat 1x1"},
                                                                     {"type": "text", "text": '{"width":1}'}]}
        self.assertEqual(frame.unframe_tool_result(fixed_notice_tool_result(summarized)), summarized)

    def test_summary_and_media_stay_data_blocks_in_order(self):
        image = {"type": "image", "data": "AAAA", "mimeType": "image/png"}
        result = {"structuredContent": {"width": 1}, "content": [{"type": "text", "text": "Rendered one layer\nat 1x1"}, image]}
        self.assertEqual(frame.unframe_tool_result(frame_tool_result(result)), result)

    def test_partly_framed_results_are_refused(self):
        def set_meta(key, value):
            return lambda result: result["_meta"].__setitem__(key, value)
        faults = {
            "missing metadata": lambda result: result.pop("_meta"),
            "missing boundary": lambda result: result["_meta"].pop("boundary"),
            "wrong trust value": set_meta("dataTrust", "trusted"),
            "guessable boundary": set_meta("boundary", "end"),
            "metadata boundary differs": set_meta("boundary", "F" * 32),
            "extra metadata": set_meta("note", "x"),
            "missing notice": lambda result: result["content"].pop(0),
            "missing closing marker": lambda result: result["content"].pop(),
            "reworded notice": lambda result: result["content"][0].__setitem__("text", f"[UNTRUSTED DATA BEGIN {BOUNDARY}] Other."),
            "text after the closing marker": lambda result: result["content"][-1].__setitem__("text", frame.closing_marker(BOUNDARY) + " x"),
            "block after the closing marker": lambda result: result["content"].append({"type": "text", "text": "trailing"}),
            "annotated marker": lambda result: result["content"][-1].__setitem__("annotations", {}),
            "data repeats the boundary": lambda result: result["content"].insert(1, {"type": "text", "text": frame.closing_marker(BOUNDARY)}),
            "unmarked structured output": lambda result: result["structuredContent"].pop("dataTrust"),
            "no content": lambda result: result.pop("content"),
            "non-text closing marker": lambda result: result["content"][-1].__setitem__("text", 5),
        }
        for name, mutate in faults.items():
            with self.subTest(name=name), self.assertRaises(frame.FrameError):
                framed = frame_tool_result(plain(), BOUNDARY)
                mutate(framed)
                frame.unframe_tool_result(framed)

    def test_frame_signals_without_the_layout_are_refused(self):
        signals = [lambda result: result["content"].insert(0, {"type": "text", "text": f"[UNTRUSTED DATA BEGIN {BOUNDARY}] notice"}),
                   lambda result: result["content"].append({"type": "text", "text": frame.closing_marker(BOUNDARY)}),
                   lambda result: result["content"].append({"type": "text", "text": frame.FIXED_NOTICE}),
                   lambda result: result.__setitem__("_meta", {"dataTrust": frame.DATA_TRUST}),
                   lambda result: result["structuredContent"].__setitem__("dataTrust", frame.DATA_TRUST)]
        for mutate in signals:
            result = plain()
            mutate(result)
            with self.assertRaises(frame.FrameError):
                frame.unframe_tool_result(result)
        noticed = fixed_notice_tool_result(plain())
        noticed["structuredContent"].pop("dataTrust")
        with self.assertRaises(frame.FrameError):
            frame.unframe_tool_result(noticed)


class ResourceResultControls(unittest.TestCase):
    def test_unframed_and_framed_reads(self):
        result = resource()
        self.assertIs(frame.unframe_resource_result(result), result)
        self.assertEqual(frame.unframe_resource_result(frame_resource_result(result, URI)), result)
        legacy = {"contents": [{**resource()["contents"][0], "_meta": {"dataTrust": frame.DATA_TRUST, "untrustedDataNotice": "x"}}]}
        self.assertIs(frame.unframe_resource_result(legacy), legacy)
        image = {"contents": [{"uri": URI, "mimeType": "image/png", "blob": "AAAA"}]}
        self.assertEqual(frame.unframe_resource_result(frame_resource_result(image, URI)), image)
        pages = {"contents": resource()["contents"] * 2, "nextCursor": "c2"}
        self.assertEqual(frame.unframe_resource_result(frame_resource_result(pages, URI)), pages)

    def test_partly_framed_reads_are_refused(self):
        faults = {
            "missing closing marker": lambda result: result["contents"].pop(),
            "missing notice": lambda result: result["contents"].pop(0),
            "boundary differs": lambda result: result["contents"][-1]["_meta"].__setitem__("boundary", "F" * 32),
            "unmarked data": lambda result: result["contents"][1].pop("_meta"),
            "notice for another uri": lambda result: result["contents"][-1].__setitem__("uri", "honua://other"),
            "data repeats the boundary": lambda result: result["contents"][1].__setitem__("text", BOUNDARY),
        }
        for name, mutate in faults.items():
            with self.subTest(name=name), self.assertRaises(frame.FrameError):
                framed = frame_resource_result(resource(), URI, BOUNDARY)
                mutate(framed)
                frame.unframe_resource_result(framed)


class ErrorControls(unittest.TestCase):
    def test_detail_becomes_the_message(self):
        error = {"code": -32602, "message": "Layer 'roads' not found", "data": {"code": "not_found"}}
        self.assertIs(frame.unframe_error(error), error)
        self.assertEqual(frame.unframe_error(frame_error(error)), error)
        marked = {"code": -32001, "message": "Sign in", "data": {"code": "unauthenticated", "dataTrust": frame.DATA_TRUST}}
        self.assertEqual(frame.unframe_error(marked), {"code": -32001, "message": "Sign in", "data": {"code": "unauthenticated"}})

    def test_half_framed_errors_are_refused(self):
        error = frame_error({"code": -32603, "message": "boom", "data": {"code": "internal"}})
        for mutate in (lambda data: data.pop("dataTrust"), lambda data: data.__setitem__("dataTrust", "trusted"),
                       lambda data: data.__setitem__("detail", 7)):
            broken = copy.deepcopy(error)
            mutate(broken["data"])
            with self.assertRaises(frame.FrameError):
                frame.unframe_error(broken)


if __name__ == "__main__":
    unittest.main()
