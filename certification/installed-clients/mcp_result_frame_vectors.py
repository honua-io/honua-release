"""Checks that one validator reads a result unframed, framed or behind the fixed notice, and refuses a half frame."""
from __future__ import annotations

import copy

from mcp_result_frame_fixture import (fixed_notice_tool_result, frame_resource_result, frame_tool_result,
                                      half_framed_resource_result, half_framed_tool_result)


def assert_tool_frames(case, read, result):
    variants = {"unframed": copy.deepcopy(result), "framed": frame_tool_result(result),
                "fixed-notice": fixed_notice_tool_result(result)}
    outputs = {}
    for name, variant in variants.items():
        with case.subTest(frame=name):
            outputs[name] = read(variant)
    case.assertTrue(all(output == outputs["unframed"] for output in outputs.values()))
    with case.subTest(frame="half"), case.assertRaises(ValueError):
        read(half_framed_tool_result(result))


def assert_resource_frames(case, read, result):
    uri = result["contents"][0]["uri"]
    case.assertEqual(read(frame_resource_result(result, uri)), read(copy.deepcopy(result)))
    with case.subTest(frame="half"), case.assertRaises(ValueError):
        read(half_framed_resource_result(result, uri))
