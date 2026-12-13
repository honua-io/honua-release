"""gRPC-Web calls to the stack's FeatureService, compiled at run time from the geospatial-grpc protos."""
from __future__ import annotations

import importlib
import struct
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from google.protobuf import json_format

PROTO = "geospatial/v1/feature_service.proto"
SERVICE = "geospatial.v1.FeatureService"
TRAILER_FLAG = 0x80


def compile_feature_service(proto_root: Path):
    """Compile the FeatureService protos into a temporary package and return the generated module."""
    from grpc_tools import protoc
    import grpc_tools

    out = Path(tempfile.mkdtemp(prefix="live-round-proto-"))
    include = Path(grpc_tools.__file__).parent / "_proto"
    sources = sorted(str(path.relative_to(proto_root)) for path in (proto_root / "geospatial/v1").glob("*.proto"))
    status = protoc.main(["protoc", f"-I{proto_root}", f"-I{include}", f"--python_out={out}", *sources])
    if status != 0:
        raise RuntimeError(f"protoc failed on {proto_root}")
    sys.path.insert(0, str(out))
    return importlib.import_module("geospatial.v1.feature_service_pb2")


@dataclass(frozen=True)
class GrpcResult:
    http_status: int
    grpc_status: str | None
    grpc_message: str | None
    messages: list[dict]

    @property
    def ok(self) -> bool:
        return self.http_status == 200 and self.grpc_status in (None, "0") and bool(self.messages)


def _frame(payload: bytes) -> bytes:
    return struct.pack(">BI", 0, len(payload)) + payload


def _frames(body: bytes):
    offset = 0
    while offset + 5 <= len(body):
        flag, length = struct.unpack(">BI", body[offset:offset + 5])
        yield flag, body[offset + 5:offset + 5 + length]
        offset += 5 + length


class FeatureServiceClient:
    """Unary FeatureService methods over gRPC-Web with JSON-shaped requests and responses."""

    def __init__(self, stack, module):
        self.stack = stack
        self.module = module

    def call(self, method: str, request: dict, *, key: str | None = None) -> GrpcResult:
        descriptor = self.module.DESCRIPTOR.services_by_name["FeatureService"].methods_by_name[method]
        request_type = self._message(descriptor.input_type.name)
        response_type = self._message(descriptor.output_type.name)
        payload = json_format.ParseDict(request, request_type()).SerializeToString()
        response = self.stack.post(f"/{SERVICE}/{method}", key=key, data=_frame(payload), headers={
            "Content-Type": "application/grpc-web+proto", "X-Grpc-Web": "1"})
        trailers = {}
        messages = []
        for flag, data in _frames(response.content):
            if flag & TRAILER_FLAG:
                trailers.update(_trailers(data))
            else:
                decoded = response_type.FromString(data)
                messages.append(json_format.MessageToDict(decoded, preserving_proto_field_name=False))
        status = response.headers.get("grpc-status") or trailers.get("grpc-status")
        message = response.headers.get("grpc-message") or trailers.get("grpc-message")
        return GrpcResult(response.status_code, status, message, messages)

    def _message(self, name: str):
        for module_name in ("feature_service_pb2", "common_pb2", "attachment_types_pb2"):
            module = importlib.import_module(f"geospatial.v1.{module_name}")
            if hasattr(module, name):
                return getattr(module, name)
        raise KeyError(name)


def _trailers(data: bytes) -> dict:
    lines = data.decode("utf-8", errors="replace").split("\r\n")
    pairs = (line.split(":", 1) for line in lines if ":" in line)
    return {name.strip().lower(): value.strip() for name, value in pairs}
