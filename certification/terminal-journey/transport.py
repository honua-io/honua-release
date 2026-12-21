"""Credential-safe live transports; responses stay private to the executor."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import discovery

sys.path.append(str(Path(__file__).resolve().parents[2] / "tools"))
from mcp_result_view import FrameError, unframe_error, unframe_resource_result, unframe_tool_result  # noqa: E402

MAX_BYTES = 4 * 1024 * 1024
# Above the 30 s integration ceiling of an API Gateway HTTP API (and the 30 s Lambda timeout the
# serverless cell sets), so a request the candidate never answers is recorded with the gateway's own
# status (503 after 30 s) rather than as a client socket timeout racing it (run 40961202761).
HTTP_TIMEOUT_SECONDS = 35


class ExecutionError(RuntimeError):
    def __init__(self, command, reason, *, blocked=False, blocked_by=None, problem=None):
        # blocked_by names the tracked dependency of a blocked step when it is more precise than
        # the journey driver itself (for example a capability the target topology does not offer).
        # problem holds the masked typed fields of a candidate tool error (tool_error), if any.
        self.command, self.reason, self.blocked = command, reason, blocked
        self.blocked_by = list(blocked_by or [])
        self.problem = dict(problem or {})
        super().__init__(f"{command}: {reason}")


class ActionRejected(ExecutionError):
    """The selected action itself was refused before its candidate write: outside the stage's bounded
    view, not a typed call, or arguments that fail the observed schema or fixture bindings. Only this
    class is model feedback; independent read-only preconditions may precede refusal. Every other
    ExecutionError is a candidate or execution failure."""


# The typed fields of an MCP tool error (honua-server McpToolHelpers.ErrorResult mirrors the problem
# envelope in structuredContent) that a receipt may name. Only these scalar members are kept; the
# message is masked and bounded. Nothing else of the tool output reaches a receipt.
TOOL_ERROR_FIELDS = ("type", "title", "code", "reasonCode", "missingDependency", "capability", "kind",
                     "retryable", "approvalRequired")
TOOL_ERROR_MESSAGE_CHARS = 200


def _bounded_token(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if not isinstance(value, str):
        return None
    text = re.sub(r"[^ -~]", "?", value).strip()
    return text[:120] if text and not discovery._SENSITIVE.search(text) else None


def credential_values(credentials):
    """Credential values a candidate message must never carry into a receipt."""
    if not isinstance(credentials, dict):
        return []
    return [value.removeprefix("Bearer ") for value in credentials.values() if isinstance(value, str)]


def _scrub(text, secrets):
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 8:
            text = text.replace(secret, "[redacted]")
    return text


def masked_fields(values, secrets=()):
    """Bounded scalar evidence for a receipt: tokens kept, the message masked and bounded.

    The candidate's error envelope is untrusted, so the run's own credentials are scrubbed from every
    retained field, not only the message.
    """
    fields = {}
    for name, value in values.items():
        if name == "message":
            continue
        token = _bounded_token(_scrub(value, secrets) if isinstance(value, str) else value)
        if token is not None:
            fields[name] = token
    message = values.get("message")
    if isinstance(message, str) and message.strip():
        masked = discovery.excerpt(_scrub(message, secrets).encode("utf-8"))
        fields["message"] = (masked if len(masked) <= TOOL_ERROR_MESSAGE_CHARS
                             else masked[:TOOL_ERROR_MESSAGE_CHARS] + "...(truncated)")
    return fields


def describe_fields(fields):
    return "; ".join(f"{name}={json.dumps(value) if name == 'message' else value}" for name, value in fields.items())


def has_execution_evidence(value):
    """Inspect private wire data before allowlisted error fields are masked for receipts."""
    if isinstance(value, dict):
        return any(key in {"jobId", "operationId", "operationInstanceId", "jobStatus", "resourceUri", "jobCreatedAt"}
                   and item or has_execution_evidence(item) for key, item in value.items())
    if isinstance(value, list):
        return any(has_execution_evidence(item) for item in value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return False
        return isinstance(parsed, (dict, list)) and has_execution_evidence(parsed)
    return False


# A bounded opaque identity the candidate returns (proposal, operation, resource ids).
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}\Z")
PROPOSAL_URI = "honua://proposals/"


def pending_approval(result):
    """The proposal id of a typed approval-required refusal, else None.

    honua-server returns `failed_precondition` with approvalRequired and the proposal's resume
    resource when a gated call was filed as a proposal. That resource URI is not execution evidence.
    """
    content = result.get("structuredContent") if isinstance(result, dict) else None
    if (not isinstance(content, dict) or result.get("isError") is not True
            or content.get("approvalRequired") is not True or content.get("code") != "failed_precondition"):
        return None
    proposal = content.get("proposalId")
    if not isinstance(proposal, str) or not TOKEN.fullmatch(proposal):
        return None
    return proposal if content.get("resourceUri") == PROPOSAL_URI + proposal else None


def without_resume_resource(result):
    """A pending-approval refusal minus only its proposal's resume URI, so any other evidence still counts."""
    proposal = pending_approval(result)
    if proposal is None:
        return result

    def strip(value):
        if isinstance(value, dict) and value.get("resourceUri") == PROPOSAL_URI + proposal:
            return {key: item for key, item in value.items() if key != "resourceUri"}
        return value

    def strip_text(block):
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            return block
        try:
            return {**block, "text": json.dumps(strip(json.loads(block["text"])))}
        except ValueError:
            return block

    return {**result, "structuredContent": strip(result["structuredContent"]),
            "content": [strip_text(block) for block in result.get("content") or []]}


def tool_error(result, secrets=()):
    """The typed problem a candidate tool error carries, masked; never raw tool output."""
    content = result.get("structuredContent")
    content = content if isinstance(content, dict) else {}
    nested = content.get("error") if isinstance(content.get("error"), dict) else {}
    values = {name: content.get(name, nested.get(name)) for name in TOOL_ERROR_FIELDS}
    message = content.get("message", content.get("detail", nested.get("message")))
    if not isinstance(message, str):
        texts = [block.get("text") for block in result.get("content") or []
                 if isinstance(block, dict) and isinstance(block.get("text"), str)]
        message = texts[0] if texts and not texts[0].lstrip().startswith(("{", "[")) else None
    return masked_fields({**values, "message": message}, secrets)


def unframed(command, read, value):
    """The value as an unframed server sends it; a partly framed value is refused."""
    try:
        return read(value)
    except FrameError as exc:
        raise ExecutionError(command, "candidate result is partly framed") from exc


def describe_tool_error(fields):
    if not fields:
        return "candidate returned an MCP tool error without a typed problem"
    return f"candidate returned an MCP tool error ({describe_fields(fields)})"


def elapsed_ms(started):
    return int((time.monotonic() - started) * 1000)


def request_failure(exc, started, secrets=()):
    """Why a candidate request produced no HTTP status: the exception class (the URLError's
    underlying reason when it has one), a masked bounded message and the elapsed time. Nothing of
    the request itself (URL, headers, body) is kept."""
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    cause = reason if isinstance(reason, BaseException) else exc
    message = str(reason)
    fields = masked_fields({"exception": type(cause).__name__, "message": message}, secrets)
    # Ordered for the receipt: what failed, how long it took, then the masked message.
    return {"exception": fields.get("exception", "unknown"), "elapsedMs": str(elapsed_ms(started)),
            "timeoutS": str(HTTP_TIMEOUT_SECONDS), **({"message": fields["message"]} if "message" in fields else {})}


def safe_url(base, path):
    """Forbid credentials, query strings, fragments and cross-origin artifacts."""
    wanted = urllib.parse.urlsplit(urllib.parse.urljoin(base.rstrip("/") + "/", path))
    origin = urllib.parse.urlsplit(base)
    if (wanted.scheme, wanted.netloc) != (origin.scheme, origin.netloc) or (
            wanted.username or wanted.password or wanted.query or wanted.fragment):
        raise ExecutionError("artifact read", "URL is outside the candidate origin or contains private parameters")
    # Reuse discovery's HTTPS/loopback policy before any credential is sent.
    discovery.HttpSession(urllib.parse.urlunsplit(wanted), "")
    return urllib.parse.urlunsplit(wanted)


class Transport:
    def __init__(self, base_url, proxy, honua, workdir, credentials):
        safe_url(base_url, "/")
        self.base_url, self.proxy, self.honua = base_url, proxy, honua
        self.workdir, self.credentials = Path(workdir), credentials
        self.opener = urllib.request.build_opener(discovery._NoRedirect())

    def credential(self, principal):
        value = self.credentials[principal]
        value = value() if callable(value) else value
        if not isinstance(value, str) or not value:
            raise ExecutionError("principal", "configured credential is unavailable")
        self._issued_credentials = [*(getattr(self, "_issued_credentials", [])), value]
        return value

    def http(self, method, path, *, principal="proposer", body=None, expected=(200,), extra_headers=None):
        url = safe_url(self.base_url, path)
        headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
        headers.update(extra_headers or {})
        if principal is not None:
            credential = self.credential(principal)
            if credential.startswith("Bearer "):
                headers["Authorization"] = credential
            else:
                headers["X-API-Key"] = credential
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        if data is not None:
            headers["Content-Type"] = "application/json"
        label = f"{method} {urllib.parse.urlsplit(url).path}"
        discovery.record_call("rest", label)
        discovery.record_http(method, url, None, None)
        self.last_response_headers = {}
        started = time.monotonic()
        try:
            with self.opener.open(urllib.request.Request(url, data=data, headers=headers, method=method),
                                  timeout=HTTP_TIMEOUT_SECONDS) as response:
                raw, status = response.read(MAX_BYTES + 1), response.status
                self.last_response_headers = {k.lower(): v for k, v in response.headers.items()}
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(MAX_BYTES + 1), exc.code
            self.last_response_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        except (OSError, urllib.error.URLError) as exc:
            raise ExecutionError(label, "candidate request failed ("
                                 + describe_fields(request_failure(exc, started, self.secret_values())) + ")") from exc
        discovery.record_http(method, url, status, raw)
        if status not in expected:
            raise ExecutionError(label, f"HTTP {status} (elapsedMs={elapsed_ms(started)})")
        if len(raw) > MAX_BYTES:
            raise ExecutionError(label, "response exceeds byte bound")
        return raw, status

    def response_header(self, name):
        """A header of the last response this transport received, or None. Used for the
        server's per-instance identity (`Honua-Instance`, honua-server#5790)."""
        value = (getattr(self, "last_response_headers", None) or {}).get(name.lower())
        return value if isinstance(value, str) else None

    def get_json(self, path, **kwargs):
        self.last_json_observation = None
        raw, _ = self.http("GET", path, **kwargs)
        try:
            value = discovery.parse(raw)
            self.last_json_observation = {"path": path, "responseSha256": hashlib.sha256(raw).hexdigest(),
                                          "responseBytes": len(raw)}
            return value
        except discovery.DiscoveryError as exc:
            raise ExecutionError("GET " + path, "candidate did not return valid bounded JSON") from exc

    def tool(self, name, arguments, view, principal="proposer"):
        """Re-negotiate the bounded view on the actual installed proxy session."""
        import probes

        if not self.proxy or not self.proxy.is_file():
            raise ExecutionError(name, "verified installed proxy is unavailable", blocked=True)
        credential = self.credential(principal)
        bearer = credential.startswith("Bearer ")
        with probes.McpProxySession(str(self.proxy), self.base_url + "/mcp",
                                    {"HONUA_API_KEY": "" if bearer else credential,
                                     "HONUA_ADMIN_KEY": "",
                                     "HONUA_MCP_AUTH_TOKEN": credential[7:] if bearer else ""}) as session:
            initialized = session.initialize(workflow_view="setup")
            if "error" in initialized:
                raise ExecutionError(name, "proxy initialize refused")
            current = session.request("tools/list", {"view": "setup"})
            result = current.get("result", {})
            if (result.get("_meta") != view["metadata"] or result.get("tools") != view["tools"]):
                raise ExecutionError(name, "bounded authority changed since observation")
            if name not in {tool["name"] for tool in result["tools"]}:
                raise ExecutionError(name, "tool is outside the initialize-bound view")
            discovery.record_call("mcp", name)
            response = session.request("tools/call", {"name": name, "arguments": arguments})
            result = response.get("result")
            if "error" in response or not isinstance(result, dict):
                # A JSON-RPC error carries the same typed problem in error.data; name it (masked).
                error = unframed(name, unframe_error, response["error"]) if isinstance(response.get("error"), dict) else {}
                data = error.get("data") if isinstance(error.get("data"), dict) else {}
                if has_execution_evidence(response):
                    # Fixed diagnostic only: private identities/output never enter the receipt.
                    raise ExecutionError(name, "candidate error carries contradictory execution evidence")
                fields = tool_error({"structuredContent": {"message": error.get("message"), **data}},
                                    self.secret_values())
                raise ExecutionError(name, "candidate tool call refused"
                                     + (f" ({describe_fields(fields)})" if fields else ""), problem=fields)
            result = unframed(name, unframe_tool_result, result)
            if "isError" in result and type(result["isError"]) is not bool:
                raise ExecutionError(name, "candidate tool result has a nonboolean error marker")
            if result.get("isError") is True and has_execution_evidence(without_resume_resource(result)):
                raise ExecutionError(name, "candidate error carries contradictory execution evidence")
            return result

    def resource_read(self, uri, view, principal="proposer"):
        """Read the admitted catalog through the same initialized, authority-checked proxy."""
        import probes

        if uri != "honua://catalog/processes" and not (uri.startswith(PROPOSAL_URI)
                                                         and TOKEN.fullmatch(uri[len(PROPOSAL_URI):])):
            raise ActionRejected("resource read", "resource is outside the current stage and bounded view")
        if not self.proxy or not self.proxy.is_file():
            raise ExecutionError("resource read", "verified installed proxy is unavailable", blocked=True)
        credential = self.credential(principal)
        bearer = credential.startswith("Bearer ")
        with probes.McpProxySession(str(self.proxy), self.base_url + "/mcp",
                                    {"HONUA_API_KEY": "" if bearer else credential,
                                     "HONUA_ADMIN_KEY": "",
                                     "HONUA_MCP_AUTH_TOKEN": credential[7:] if bearer else ""}) as session:
            if "error" in session.initialize(workflow_view="setup"):
                raise ExecutionError("resource read", "proxy initialize refused")
            current = session.request("tools/list", {"view": "setup"}).get("result", {})
            if current.get("_meta") != view["metadata"] or current.get("tools") != view["tools"]:
                raise ExecutionError("resource read", "bounded authority changed since observation")
            discovery.record_call("mcp", "resources/read")
            response = session.request("resources/read", {"uri": uri})
            if "error" in response or not isinstance(response.get("result"), dict):
                raise ExecutionError("resource read", "candidate resource read refused")
            unframed("resource read", unframe_resource_result, response["result"])
            return response["result"]

    def secret_values(self):
        return credential_values(self.credentials) + [v.removeprefix("Bearer ")
            for v in getattr(self, "_issued_credentials", [])]

    def cli_approve(self, proposal_id, principal):
        return self.cli_admin("operate", "approveOperationProposal", principal,
                              path={"id": proposal_id}, yes=True, label="approveOperationProposal")

    def cli_admin(self, group, operation, principal, *, path=None, body=None, content_type=None,
                  yes=False, label=None):
        """Run one fixed `honua admin <group> <operation>` from the verified installed CLI.

        Arguments are built here from harness-owned values; nothing is shell-parsed and no
        model argv reaches the child. Credentials travel only in the child environment.
        """
        label = label or f"honua admin {group} {operation}"
        if not self.honua or not self.honua.is_file():
            raise ExecutionError(label, "verified installed honua CLI is unavailable", blocked=True)
        discovery.record_call("cli", operation)
        args = [str(self.honua), "admin", group, operation, "--base-url", self.base_url, "--json"]
        for name, value in (path or {}).items():
            args += ["--path", f"{name}={value}"]
        if body is not None:
            args += ["--body", json.dumps(body, allow_nan=False, separators=(",", ":"))]
        if content_type:
            args += ["--content-type", content_type]
        args += ["--profile", principal]
        if yes:
            args.append("--yes")
        profiles = self.workdir / "profiles"
        profiles.mkdir(parents=True, exist_ok=True, mode=0o700)
        profiles.chmod(0o700)
        config = profiles / "config.json"
        config.touch(mode=0o600, exist_ok=True)
        config.chmod(0o600)
        config.write_text(json.dumps({"profiles": {name: {"baseUrl": self.base_url}
                                                  for name in ("operator", "proposer", "approver")}}))
        credential = self.credential(principal)
        bearer = credential.startswith("Bearer ")
        env = {"PATH": os.environ.get("PATH", ""),
               "HONUA_BEARER_TOKEN" if bearer else "HONUA_ADMIN_KEY": credential[7:] if bearer else credential,
               "HONUA_CONFIG_HOME": str(self.workdir / "profiles")}
        try:
            result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=120, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ExecutionError(label, "typed CLI could not execute") from exc
        # Never retain stdout/stderr in a receipt, including on failure.
        if len(result.stdout.encode()) > MAX_BYTES:
            raise ExecutionError(label, "CLI response exceeds byte bound")
        try:
            document = json.loads(result.stdout)
        except (ValueError, TypeError):
            document = None
        return result.returncode, document
