"""Verify harnesses and probes use grouped RateLimiting:General / Throttles settings."""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = REPO_ROOT / "tools"
E2E_DIR = REPO_ROOT / "e2e"
for path in (TOOLS_DIR, E2E_DIR):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import historical_candidate  # noqa: E402
import rc2_live_proxy_probe as proxy_probe  # noqa: E402

ALLOWED_GROUPS = frozenset({"General", "Throttles"})
RATE_LIMIT_KEY_RE = re.compile(r"RateLimiting(?:__|:)([A-Za-z0-9]+)")
COMPOSE_FILES = (
    "e2e/harness/compose.candidate.yml",
    "e2e/harness/compose.console-s4.yml",
    "e2e/harness/compose.security-regression.yml",
    "e2e/local-docker/docker-compose.yml",
    "e2e/dr-drill/compose.full-platform.yml",
)


def _removed_rate_limit_keys(keys: list[str]) -> list[str]:
    removed = []
    for key in keys:
        match = RATE_LIMIT_KEY_RE.match(key)
        if match and match.group(1) not in ALLOWED_GROUPS:
            removed.append(key)
    return removed


def _compose_server_env(relative_path: str) -> dict[str, str]:
    doc = yaml.load((REPO_ROOT / relative_path).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    env = doc["services"]["server"]["environment"]
    if isinstance(env, dict):
        return env
    return dict(item.split("=", 1) for item in env if "=" in item)


@pytest.mark.parametrize("relative_path", COMPOSE_FILES)
def test_compose_files_set_no_removed_rate_limit_settings(relative_path: str) -> None:
    env = _compose_server_env(relative_path)
    assert _removed_rate_limit_keys(list(env)) == []


def test_removed_rate_limit_detector_flags_legacy_keys_and_accepts_groups() -> None:
    keys = [
        "RateLimiting__Enabled",
        "RateLimiting__GlobalRequestsPerMinute",
        "RateLimiting__StatusCode",
        "RateLimiting__General__Enabled",
        "RateLimiting__Throttles__Enabled",
        "RateLimiting:General:QueryRequestsPerMinute",
    ]
    assert _removed_rate_limit_keys(keys) == [
        "RateLimiting__Enabled",
        "RateLimiting__GlobalRequestsPerMinute",
        "RateLimiting__StatusCode",
    ]


@pytest.mark.parametrize(
    "relative_path",
    ("e2e/harness/compose.candidate.yml", "e2e/harness/compose.console-s4.yml"),
)
def test_default_harnesses_rely_on_general_rate_limiting_off_by_default(relative_path: str) -> None:
    env = _compose_server_env(relative_path)
    assert not any(key.startswith("RateLimiting__General__") for key in env)


def test_security_regression_overlay_enables_grouped_general_rate_limiting() -> None:
    env = _compose_server_env("e2e/harness/compose.security-regression.yml")
    assert env["RateLimiting__General__Enabled"] == "true"
    assert env["RateLimiting__General__GlobalRequestsPerMinute"] == "600"


def test_rc2_live_proxy_probe_uses_grouped_general_rate_limiting() -> None:
    env = dict(entry.split("=", 1) for entry in proxy_probe._proxy_server_env())
    assert _removed_rate_limit_keys(list(env)) == []
    assert env["RateLimiting__General__Enabled"] == "true"
    assert env["RateLimiting__General__GlobalRequestsPerMinute"] == "500"
    assert env["RateLimiting__General__QueryRequestsPerMinute"] == "200"
    assert env["RateLimiting__General__MetadataRequestsPerMinute"] == str(
        proxy_probe.RATE_LIMIT_METADATA_RPM
    )


def test_console_read_approve_harness_sets_no_removed_rate_limit_settings() -> None:
    source = (REPO_ROOT / "certification/console-read-approve/run.py").read_text(encoding="utf-8")
    keys = [match.group(0) for match in RATE_LIMIT_KEY_RE.finditer(source)]
    assert _removed_rate_limit_keys(keys) == []


def test_historical_rate_limit_fixture_applies_only_to_pinned_receipt() -> None:
    current = f"ghcr.io/honua-io/honua-server@sha256:{'a' * 64}"
    assert historical_candidate.env_file(current) == ""
    fixture = Path(
        historical_candidate.env_file(
            f"{historical_candidate._REPOSITORY}@{historical_candidate._RECEIPT_DIGEST}"
        )
    )
    entries = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in fixture.read_text(encoding="utf-8").splitlines()
        if line and not line.startswith("#")
    }
    assert entries["RateLimiting__Enabled"] == "false"
