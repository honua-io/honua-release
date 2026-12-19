"""Shared FeatureServer service-layer index resolution for Python SDK drivers."""
from __future__ import annotations

from typing import Any


def service_layer_index(client: Any, service: str, layer_name: str) -> int:
    """Return the unique integer FeatureServer layer id listed for layer_name in the service metadata."""
    layers = client.feature_server(service).metadata().get("layers") or []
    ids = [layer.get("id") for layer in layers if layer.get("name") == layer_name]
    if len(ids) != 1 or type(ids[0]) is not int:
        raise LookupError(f"the {service} service document lists {len(ids)} layers named {layer_name!r}")
    return ids[0]
