"""The shared MCP result unframing rules, for readers under tools/ and the certification journeys."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

HELPER = Path(__file__).resolve().parents[1] / 'certification/installed-clients/mcp_result_frame.py'


def _load_helper():
    loaded = sys.modules.get('mcp_result_frame')
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location('mcp_result_frame', HELPER)
    module = importlib.util.module_from_spec(spec)
    sys.modules['mcp_result_frame'] = module
    spec.loader.exec_module(module)
    return module


_frame = _load_helper()
FrameError = _frame.FrameError
unframe_tool_result = _frame.unframe_tool_result
unframe_resource_result = _frame.unframe_resource_result
unframe_error = _frame.unframe_error


def structured_output(result):
    """The structuredContent of a tool result as an unframed server sends it; None when there is none."""
    if not isinstance(result, dict):
        return None
    return unframe_tool_result(result).get('structuredContent')
