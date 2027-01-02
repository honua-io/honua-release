"""Each client reads the journey layer through the stack origin with its own default user agent."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
INSTALLED_CLIENTS = ROOT / "certification" / "installed-clients"
KEY_ENV = "HONUA_GATE_STACK_KEY"
SYSTEM_PYTHON = "/usr/bin/python3"
CHILD_TIMEOUT_SECONDS = 600
HTTP_TIMEOUT_SECONDS = 120
PAGE_LIMIT = 1000
MAX_PAGES = 50
DETAIL_CHARS = 600
FORBIDDEN = re.compile(r"\b403\b|\bforbidden\b", re.IGNORECASE)
OGR_FEATURE = re.compile(r"^OGRFeature\(", re.MULTILINE)


@dataclass(frozen=True)
class Target:
    """The published journey layer on one stack, the keys that read it (agent_key on /mcp) and the clients' directory."""
    origin: str
    key: str
    agent_key: str
    collection_id: str
    service: str
    pins: dict[str, Any]
    work: Path

    @property
    def landing_url(self) -> str:
        return f"{self.origin}/ogc/features"

    @property
    def collection_url(self) -> str:
        return f"{self.landing_url}/collections/{self.collection_id}"


@dataclass(frozen=True)
class Reading:
    """What one client observed: count is None when the read did not complete."""
    client: str
    count: int | None
    forbidden: int = 0
    user_agent: str | None = None
    detail: str = ""


def count_forbidden(text: str) -> int:
    """Lines of client output that report an HTTP 403 refusal."""
    return sum(1 for line in text.splitlines() if FORBIDDEN.search(line))


def same_origin(url: str, origin: str) -> bool:
    link, stack = urlsplit(url), urlsplit(origin)
    return (link.scheme, link.netloc) == (stack.scheme, stack.netloc)


def next_link(page: dict[str, Any]) -> str | None:
    links = page.get("links") if isinstance(page.get("links"), list) else []
    return next((link.get("href") for link in links if isinstance(link, dict) and link.get("rel") == "next"), None)


def pin_label(pin: dict[str, Any]) -> str:
    return f"{pin['package']} {pin['version']}"


def load_module(name: str, path: Path) -> ModuleType:
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def installed_clients() -> ModuleType:
    return load_module("installed_clients_run", INSTALLED_CLIENTS / "run.py")


def run_child(command: list[str], env: dict[str, str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, env=env, cwd=cwd, text=True, capture_output=True,
                          timeout=CHILD_TIMEOUT_SECONDS, check=False)


def child_reading(proc: subprocess.CompletedProcess[str], client: str) -> Reading:
    """A child prints one JSON line {"count": n, "client"?: label}; anything else is a failed read."""
    output = proc.stdout + proc.stderr
    forbidden = count_forbidden(output)
    lines = proc.stdout.strip().splitlines()
    try:
        reported = json.loads(lines[-1]) if proc.returncode == 0 and lines else {}
    except json.JSONDecodeError:
        reported = {}
    count = reported.get("count") if type(reported.get("count")) is int else None
    detail = "" if count is not None else f"exit {proc.returncode}: {output[-DETAIL_CHARS:]}"
    return Reading(reported.get("client") or client, count, forbidden, detail=detail)


def read_gdal(target: Target) -> Reading:
    version = run_child(["ogrinfo", "--version"], dict(os.environ)).stdout.strip()
    client = version.split(",")[0] or "GDAL"
    env = {**os.environ, "GDAL_HTTP_HEADERS": f"X-API-Key: {target.key}"}
    proc = run_child(["ogrinfo", "-ro", "-al", "-q", f"OAPIF:{target.collection_url}"], env)
    if proc.returncode:
        return child_reading(proc, client)
    return Reading(client, len(OGR_FEATURE.findall(proc.stdout)), count_forbidden(proc.stderr))


def read_pyqgis(target: Target) -> Reading:
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    command = [SYSTEM_PYTHON, str(HERE / "pyqgis_read.py"), target.landing_url, target.collection_id]
    return child_reading(run_child(command, env), "QGIS")


def read_requests(target: Target) -> Reading:
    client = f"requests {requests.__version__}"
    url: str | None = f"{target.collection_url}/items?limit={PAGE_LIMIT}"
    count = forbidden = 0
    agent = None
    with requests.Session() as session:
        for _ in range(MAX_PAGES):
            if not same_origin(url, target.origin):
                return Reading(client, None, forbidden, agent, "a next link left the stack origin")
            response = session.get(url, headers={"X-API-Key": target.key}, timeout=HTTP_TIMEOUT_SECONDS)
            agent = response.request.headers.get("User-Agent")
            forbidden += response.status_code == HTTPStatus.FORBIDDEN
            if not response.ok:
                return Reading(client, None, forbidden, agent, f"HTTP {response.status_code}: {response.text[:200]}")
            page = response.json()
            count += len(page.get("features") or [])
            url = next_link(page)
            if url is None:
                return Reading(client, count, forbidden, agent)
    return Reading(client, None, forbidden, agent, "items pagination did not finish")


def read_python_sdk(target: Target) -> Reading:
    client = pin_label(target.pins["honua-sdk-python-wheel"])
    site, detail = installed_clients()._install_python_wheels(target.pins, target.work / "pypi")
    if site is None:
        return Reading(client, None, detail=f"install failed: {detail}")
    env = {**os.environ, "PYTHONPATH": str(site)}
    command = [sys.executable, str(HERE / "python_sdk_read.py"), target.origin, target.collection_id]
    return child_reading(run_child(command, env), client)


_NODE_INSTALLS: dict[Path, tuple[Path | None, str]] = {}


def installed_node(target: Target) -> tuple[Path | None, str]:
    """The pinned MCP server with @honua/sdk-js, installed once per run as the MCP workflow cell does."""
    work = target.work / "npm"
    if work not in _NODE_INSTALLS:
        clients = installed_clients()
        mcp, companions = clients.npm_companions(target.pins, "honua-mcp-server", "honua-sdk-js")
        ok, detail = clients.install_npm(mcp, work, companion_pin=companions, sdk_probe=False)
        _NODE_INSTALLS[work] = (work if ok else None, detail)
    return _NODE_INSTALLS[work]


def read_js_sdk(target: Target) -> Reading:
    client = pin_label(target.pins["honua-sdk-js"])
    work, detail = installed_node(target)
    if work is None:
        return Reading(client, None, detail=f"install failed: {detail}")
    driver = shutil.copy2(HERE / "js_sdk_read.mjs", work / "js_sdk_read.mjs")
    proc = run_child(["node", str(driver), target.origin, target.collection_id], dict(os.environ), cwd=work)
    return child_reading(proc, client)


def mcp_tool(session: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = session.request("tools/call", {"name": name, "arguments": arguments})
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    content = result.get("structuredContent")
    if "error" in response or result.get("isError") or not isinstance(content, dict):
        raise ValueError(f"{name} failed: {response.get('error') or content}")
    return content


def read_mcp(target: Target) -> Reading:
    client = pin_label(target.pins["honua-mcp-server"])
    work, detail = installed_node(target)
    if work is None:
        return Reading(client, None, detail=f"install failed: {detail}")
    probes = installed_clients()._terminal_probes()
    try:
        count, tools = mcp_feature_count(target, probes, work / "node_modules" / ".bin" / "honua-mcp-proxy")
    except (probes.McpError, ValueError, KeyError, OSError) as error:
        return Reading(client, None, count_forbidden(str(error)), detail=f"{type(error).__name__}: {error}")
    return Reading(client, count, detail=f"tools/list returned {tools} tools")


def mcp_feature_count(target: Target, probes: ModuleType, proxy: Path) -> tuple[int, int]:
    clients = installed_clients()
    address = load_module("mcp_layer_address", INSTALLED_CLIENTS / "mcp_layer_address.py")
    with probes.McpProxySession([str(proxy)], f"{target.origin}/mcp", env={"HONUA_API_KEY": target.agent_key}) as session:
        clients.validate_initialize(session.initialize())
        tools = session.list_tools()
        listed = address.address_for_service(
            lambda arguments: mcp_tool(session, "honua_list_layers", arguments), target.service)
        content = mcp_tool(session, "honua_query_features",
                           address.query_arguments(listed, where="1=1", limit=PAGE_LIMIT))
    return len(content.get("features") or []), len(tools)
