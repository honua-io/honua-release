"""Operator calls the candidate files as proposals, approved by a person over the human session."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import discovery
import local_fixture
from identities import _token, identity, principal_identity
from transport import PROPOSAL_URI, ExecutionError, credential_values, describe_fields, masked_fields

sys.path.append(str(Path(__file__).resolve().parents[2] / "e2e" / "harness" / "lib"))
import human_approval  # noqa: E402

# Proposal states: awaiting a decision, and resolved by an approval. An approved service.publish whose
# replay materializes asynchronously stays Submitted until its handle completes.
PROPOSAL_PENDING = {"Pending", "AwaitingApproval"}
PROPOSAL_APPROVED = {"Succeeded", "Approved", "Applied", "Submitted"}
PROPOSAL_RESOLVED = PROPOSAL_APPROVED | {"Rejected", "Failed"}
HANDLE_IN_FLIGHT = {"Queued", "Running", "RequiresApproval"}
# Proposal fields an operator's refused approval must leave untouched.
PROPOSAL_STATE = ("proposalId", "status", "version", "planHash", "summary", "resolvedBy", "executionOperationId")
# The style proposal names the service by its catalog metadata id, which the server resolves from the
# requested service; the style and layer index are the operator's own values.
SERVICE_METADATA_ID = r"[^'\s]{1,200}"
# The human session helper's requests, in order, by the stage name it reports on refusal. The approval
# review is excluded from the server's OpenAPI description by design (only a person opens it), so it is
# inventoried on its own surface; the others are Admin routes the roster judges.
HUMAN_SESSION_CALLS = (("csrf", "rest", "GET /api/v1/admin/auth/csrf"),
                       ("session", "rest", "POST /api/v1/admin/auth/session"),
                       ("review", "human-session", "GET /api/v1/admin/proposals/{id}/approval-review"),
                       ("approve", "rest", "POST /api/v1/admin/proposals/{id}/approve"))
HANDLE_IDS = ("operationId", "operationInstanceId", "correlationId", "auditId")


@dataclass(frozen=True)
class GatedCall:
    """An operator call the server filed as a proposal: its stage, proposal, replay instance and summary."""
    stage: int
    proposal_id: str
    instance_id: str
    summary: re.Pattern


class GatedApprovals:
    """Approval steps shared by the executor's stages; needs principal, poll, view, transport and evidence."""

    def approve_publication(self, submitted, arguments):
        """Service publication is the human approval point: the operator proposes, a person approves.

        The approved replay reuses the submitted operation instance, so its completed handle is the
        publication's identity.
        """
        gate = GatedCall(3, identity(submitted.get("proposalId"), "honua_publish_service"),
                         identity(submitted.get("operationInstanceId"), "honua_publish_service"),
                         re.compile(re.escape(f"Publish '{arguments.get('schema')}.{arguments.get('table')}' "
                                              f"as layer '{arguments.get('layerName')}'.")))
        handle = self.approve_gated(gate)
        if handle.get("operationId") != "service.publish":
            raise ExecutionError("GET approved publication handle", "approved replay is not the service publication")
        # The handle names no URI; honua_publish_service derives it from the service name the same way.
        self.evidence["operatorApprovals"]["3"]["serviceUriSource"] = "derived-from-handle"
        return self.project_publication(handle)

    def approve_style(self, proposal_id, arguments):
        """An operator's style application on an agent transport is gated the same way.

        The handle names no style, so the style is bound by the proposal a person approved.
        """
        gate = GatedCall(4, proposal_id, self.proposal_operation_instance(proposal_id),
                         re.compile(re.escape(f"Apply style '{arguments.get('styleId')}' on service '")
                                    + SERVICE_METADATA_ID
                                    + re.escape(f"', layer '{arguments.get('serviceLayerIndex')}'.")))
        handle = self.approve_gated(gate)
        if handle.get("operationId") != "style.apply-preset":
            raise ExecutionError("GET approved style handle", "approved replay is not the style application")
        return {"status": handle.get("status"), "applied": handle.get("status") == "Completed",
                "styleId": arguments.get("styleId"), **{key: handle.get(key) for key in HANDLE_IDS}}

    def approve_plan_execution(self, submitted, arguments):
        """Agent plan execution is filed as a proposal; the approved proposal names the job it started."""
        command = "honua_execute_plan"
        plan = arguments.get("plan") or {}
        processes = ", ".join(str(step.get("processId") or step.get("kind")) for step in plan.get("steps") or [])
        gate = GatedCall(5, identity(submitted.get("proposalId"), command), "",
                         re.compile(re.escape(f"Geoprocessing plan {plan.get('planId')} ({processes})")))
        caller = self.principal(gate.stage)
        path = "/api/v1/admin/proposals/" + gate.proposal_id
        pending = self.pending_gated_proposal(gate, caller)
        self.transport.http("POST", path + "/approve", principal=caller, expected=(403,))
        after = self.transport.get_json(path, principal=caller)
        if any(after.get(key) != pending.get(key) for key in PROPOSAL_STATE):
            raise ExecutionError("approve as operator", "operator self-approval was not refused without mutation")
        _, resolution = self.resolve_by_human(pending, caller)
        final = self.poll("GET approved plan proposal", lambda: self.transport.get_json(path, principal=caller),
                          lambda value: bool(value.get("executionOperationId"))
                          or value.get("status") in PROPOSAL_RESOLVED - PROPOSAL_APPROVED)
        job_id = identity(final.get("executionOperationId"), "GET approved plan proposal")
        self.evidence.setdefault("operatorApprovals", {})[str(gate.stage)] = {
            **resolution, "operatorSelfApproval": "denied"}
        job = self.transport.get_json("/ogc/processes/jobs/" + urllib.parse.quote(job_id, safe=""), principal=caller)
        if job.get("jobID") != job_id:
            raise ExecutionError("GET approved plan job", "approved proposal names a job the candidate does not report")
        return {"jobId": job_id, "status": job.get("status"), "createdAt": job.get("created"),
                "resourceUri": "honua://jobs/" + job_id}

    def _author_tenant(self):
        if self.target.get("kind") == "local-docker":
            return local_fixture.TENANT_FIXTURE["authorTenant"]
        return None

    def approve_reopen(self, submitted):
        """A gated version reopen: the author proposes, a person approves, and the handle names the new draft."""
        operation = submitted.get("operation") or {}
        gate = GatedCall(6, identity(operation.get("proposalId"), "honua_studio_reopen_version"),
                         identity(operation.get("operationInstanceId"), "honua_studio_reopen_version"),
                         re.compile(re.escape("Execute studio.content.reopen-version with its accepted typed payload.")))
        handle = self.approve_gated(gate, reader=self.principal(8), tenant=self._author_tenant())
        if handle.get("operationId") != "studio.content.reopen-version":
            raise ExecutionError("GET approved reopen handle", "approved replay is not the version reopen")
        if handle.get("status") != "Completed":
            raise ExecutionError("GET approved reopen handle", "approved version reopen did not complete")
        draft_id = identity((handle.get("resourceIds") or {}).get("draftId"), "GET approved reopen handle")
        return {"status": handle.get("status"), "draftId": draft_id,
                "operation": {key: handle.get(key) for key in HANDLE_IDS}}

    def approve_gated(self, gate, *, reader=None, tenant=None):
        """A gated call: a person approves the exact proposal after the caller is refused.

        The proposal must name the gated call before anyone approves it, and the caller's refused
        attempt must leave it untouched. Returns the approved replay's settled handle.
        """
        path = "/api/v1/admin/proposals/" + gate.proposal_id
        caller = self.principal(gate.stage)
        observer = reader or caller
        pending = self.pending_gated_proposal(gate, observer)
        self.transport.http("POST", path + "/approve", principal=caller, expected=(403,))
        after = self.transport.get_json(path, principal=observer)
        if any(after.get(key) != pending.get(key) for key in PROPOSAL_STATE):
            raise ExecutionError("approve as operator", "operator self-approval was not refused without mutation")
        _, resolution = self.resolve_by_human(pending, observer, tenant=tenant)
        handle = self.settled_handle(gate.instance_id, observer)
        if handle.get("proposalId") not in {None, gate.proposal_id}:
            raise ExecutionError("GET approved operation handle", "approved replay handle does not join the proposal")
        self.evidence.setdefault("operatorApprovals", {})[str(gate.stage)] = {
            **resolution, "operatorSelfApproval": "denied"}
        return handle

    def pending_gated_proposal(self, gate, operator):
        pending = self.transport.get_json("/api/v1/admin/proposals/" + gate.proposal_id, principal=operator)
        if (pending.get("proposalId") != gate.proposal_id or pending.get("status") not in PROPOSAL_PENDING
                or pending.get("resolvedBy")):
            raise ExecutionError("GET gated proposal", "gated operator call did not persist awaiting approval")
        if not isinstance(pending.get("summary"), str) or not gate.summary.fullmatch(pending["summary"]):
            raise ExecutionError("GET gated proposal", "gated proposal does not describe the operator's call")
        return pending

    def settled_handle(self, instance_id, principal):
        handle = self.poll("GET approved operation handle", lambda: self.operation_handle(instance_id, principal),
                           lambda value: value.get("status") not in HANDLE_IN_FLIGHT)
        if handle.get("operationInstanceId") != instance_id:
            raise ExecutionError("GET approved operation handle", "approved replay handle does not join the proposal")
        return handle

    def proposal_operation_instance(self, proposal_id):
        """The operation instance a gated proposal will replay, from its MCP resume resource."""
        command = "read proposal resource"
        result = self.transport.resource_read(PROPOSAL_URI + proposal_id, self.view(), self.principal(4))
        try:
            document = json.loads(result["contents"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ExecutionError(command, "candidate proposal resource omitted its content") from exc
        if not isinstance(document, dict) or document.get("proposalId") != proposal_id:
            raise ExecutionError(command, "candidate proposal resource names another proposal")
        return identity(document.get("operationInstanceId"), command)

    @staticmethod
    def project_publication(handle):
        """The fields honua_publish_service projects from a completed handle (McpPublishServiceOutput)."""
        published = {**(handle.get("resourceIds") or {}), **((handle.get("result") or {}).get("details") or {})}
        service = published.get("serviceName")
        return {"status": handle.get("status"), "requiresApproval": False,
                **{key: handle.get(key) for key in HANDLE_IDS},
                "serviceName": service,
                "serviceUri": ("honua://published-services/" + urllib.parse.quote(service, safe="")
                               if isinstance(service, str) else None),
                **{key: published.get(key) for key in ("storageLayerId", "serviceLayerIndex")}}

    def operation_handle(self, instance_id, principal):
        handle = self.transport.get_json("/api/v1/operations/handles/" + instance_id, principal=principal)
        return handle.get("data", handle)

    def resolve_by_human(self, before, reader, *, tenant=None):
        """Approve through the human session and require a resolver distinct from the proposer."""
        proposal_id = identity(before.get("proposalId"), "GET approved proposal")
        path = "/api/v1/admin/proposals/" + proposal_id
        outcome = self.human_approve(proposal_id, tenant=tenant)
        final = self.poll("GET approved proposal", lambda: self.transport.get_json(path, principal=reader),
                          lambda value: value.get("status") in PROPOSAL_RESOLVED)
        if (final.get("proposalId") != proposal_id or final.get("status") not in PROPOSAL_APPROVED
                or final.get("requestedBy") != before.get("requestedBy")
                or not final.get("resolvedBy") or final["resolvedBy"] == final.get("requestedBy")):
            raise ExecutionError("GET approved proposal", "candidate did not prove separate principal resolution")
        return final, {"proposalId": proposal_id,
                       "requestedBy": principal_identity(final["requestedBy"], "GET approved proposal", "requestedBy"),
                       "resolvedBy": principal_identity(final["resolvedBy"], "GET approved proposal", "resolvedBy"),
                       "approvalChannel": _token(outcome.get("approvalChannel"))}

    def human_approve(self, proposal_id, *, tenant=None):
        """Approve as a person does in Console: a password session over HTTPS, in a child process."""
        command = "human approval session"
        channel = local_fixture.human_approval_channel(self.target, self.transport.workdir)
        if channel is None:
            raise ExecutionError(command, "target exposes no HTTPS human approval channel", blocked=True)
        options = human_approval.ApprovalOptions(cafile=channel["cafile"], tenant=tenant) if tenant else channel["cafile"]
        try:
            outcome = human_approval.approve_in_child(channel["baseUrl"], proposal_id, channel["password"], options)
        except subprocess.TimeoutExpired as exc:
            raise ExecutionError(command, "human approval session did not finish within its budget") from exc
        record_human_session_calls(proposal_id, outcome)
        if outcome.get("result") != "approved":
            seen = masked_fields({key: outcome.get(key) for key in ("result", "stage", "httpStatus", "detail")},
                                 [*credential_values(self.transport.credentials), channel["password"]])
            raise ExecutionError(command, "human approval did not approve the proposal (" + describe_fields(seen) + ")")
        return outcome


def record_human_session_calls(proposal_id, outcome):
    """Register the requests the child helper made, up to the stage it reached, in the run's inventory."""
    stages = [stage for stage, _, _ in HUMAN_SESSION_CALLS]
    if outcome.get("result") == "approved":
        reached = len(stages)
    elif outcome.get("result") == "refused" and outcome.get("stage") in stages:
        reached = stages.index(outcome["stage"]) + 1
    else:
        reached = 0
    quoted = urllib.parse.quote(proposal_id, safe="")
    for _, surface, route in HUMAN_SESSION_CALLS[:reached]:
        discovery.record_call(surface, route.replace("{id}", quoted))
