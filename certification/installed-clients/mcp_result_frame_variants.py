"""Framed, fixed-notice and half-framed variants of controlled observations, for every validator's controls."""
from __future__ import annotations

from mcp_result_frame_fixture import (fixed_notice_tool_result, frame_error, frame_resource_result, frame_tool_result,
                                      half_framed_error, half_framed_resource_result, half_framed_tool_result)


def framed_result(result, uri):
    """The response a framing server sends for this unframed tool result, resource read or RPC error."""
    if "error" in result:
        return {**result, "error": frame_error(result["error"])}
    return frame_resource_result(result, uri) if "contents" in result else frame_tool_result(result)


def half_framed_result(result, uri):
    if "error" in result:
        return {**result, "error": half_framed_error(result["error"])}
    return half_framed_resource_result(result, uri) if "contents" in result else half_framed_tool_result(result)


def entry_uri(entry):
    return entry.get("uri") or (entry.get("params") or {}).get("uri")


def frame_variants(build, entries, rebind):
    """(label, observations, refused) for a framing server, a fixed-notice server and each half-framed response."""
    framed, noticed = build(), build()
    for entry in entries(framed):
        entry["result"] = framed_result(entry["result"], entry_uri(entry))
    for entry in entries(noticed):
        if entry["result"].get("isError") is False:
            entry["result"] = fixed_notice_tool_result(entry["result"])
    yield "framed", rebind(framed), False
    yield "fixed notice", rebind(noticed), False
    for position in range(len(entries(build()))):
        value = build()
        entry = entries(value)[position]
        entry["result"] = half_framed_result(entry["result"], entry_uri(entry))
        yield f"half-framed {position}", rebind(value), True
