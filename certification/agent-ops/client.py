"""Studio AI proxy client for operator certification."""

from __future__ import annotations

import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.terminal_model_canary import (  # noqa: E402
    CandidateProxyClient,
    CanaryError,
    EndpointConfig,
    ModelFailure,
    Redactor,
    parse_model_action,
    write_receipt,
)

from constants import ARMS, SHIPPED_TEMPERATURE


class OperateClient(CandidateProxyClient):
    """Customer proxy request. Temperature is omitted on purpose."""

    def _request_body(self, messages: list[dict[str, str]], certification: dict[str, str]) -> dict[str, Any]:
        body = super()._request_body(messages, certification)
        body.pop("temperature", None)
        return body


def build_endpoint(arm_id: str) -> EndpointConfig:
    """Studio AI proxy on the composed server. The admin key is X-API-Key, as the canary uses."""
    arm = ARMS[arm_id]
    return EndpointConfig.from_environment(
        model=arm["bedrock"],
        runtime="aws-bedrock",
        require_api_key=True,
        api_key_header="x-api-key",
    )


def server_ready(endpoint: EndpointConfig, *, timeout_seconds: float = 300) -> bool:
    """Wait until the composed server answers readiness. This does not call the model."""
    base = endpoint.validated_base_url()
    root = base[:-4] if base.endswith("/api") else base
    url = root.rstrip("/") + "/healthz/ready"
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if getattr(response, "status", 200) == 200:
                    return True
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(2)


def shipped_temperature() -> int:
    return SHIPPED_TEMPERATURE


__all__ = [
    "CanaryError",
    "EndpointConfig",
    "ModelFailure",
    "OperateClient",
    "Redactor",
    "build_endpoint",
    "parse_model_action",
    "server_ready",
    "shipped_temperature",
    "write_receipt",
]
