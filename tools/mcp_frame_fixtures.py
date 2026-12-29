"""The shared framed, fixed-notice and half-framed MCP wire fixtures, for tests of readers outside installed-clients."""
from __future__ import annotations

import importlib.util

from mcp_result_view import HELPER


def _load_fixtures():
    spec = importlib.util.spec_from_file_location('mcp_result_frame_fixture', HELPER.with_name('mcp_result_frame_fixture.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_fixtures = _load_fixtures()
frame_tool_result = _fixtures.frame_tool_result
fixed_notice_tool_result = _fixtures.fixed_notice_tool_result
frame_resource_result = _fixtures.frame_resource_result
frame_error = _fixtures.frame_error
half_framed_tool_result = _fixtures.half_framed_tool_result
half_framed_resource_result = _fixtures.half_framed_resource_result
half_framed_error = _fixtures.half_framed_error
