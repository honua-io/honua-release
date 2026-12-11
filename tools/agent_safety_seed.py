"""Seed the state that certification/agent-safety/operation-fixtures.json names.

Several operations check their target before the policy decision: a folder, a published layer, a
style, a saved Studio version or a staged GP result must exist, or the submission fails validation
and the agent walk cannot show its proposal. The administrator key creates that state. The GP job
and its import preview are created by the agent itself, because the import is bound to the
requester that ran them. Every value returned here fills a ${name} placeholder in the fixtures.
"""
from __future__ import annotations

import base64
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import shlex
import struct
import subprocess
import sys
import time
import urllib.parse
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'e2e/harness/lib'))
import human_approval  # noqa: E402

TABLES = ('agent_safety_probe', 'agent_safety_probe_pub')
SERVICE = 'agentsafetyseed'
FOLDER = 'agent-safety-seed'
IMPORTED_CONNECTION = 'Imported data'
PSQL = 'docker compose -f e2e/harness/compose.candidate.yml exec -T db psql -U honua -d honua -v ON_ERROR_STOP=1 -Atc'
GP_BUFFER = '/rest/services/geoprocessing/GPServer/Buffer'
GP_POLLS = 60
PROPOSAL_ID = re.compile(r'proposal-[0-9a-f]{32}')


class SeedFailed(Exception):
    pass


def sql(statement: str) -> str:
    command = shlex.split(os.environ.get('AGENT_SAFETY_PSQL', PSQL))
    return subprocess.run([*command, statement], check=True, capture_output=True, text=True).stdout.strip()


def data(client, route: str, body=None, headers=None):
    """Call '<METHOD> <path>' and return the unwrapped JSON body and the response headers."""
    method, path = route.split(' ', 1)
    status, raw, response_headers = client.call(method, path, body, headers)
    if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
        raise SeedFailed(f'{method} {path} returned HTTP {status}')
    document = json.loads(raw) if raw.strip() else None
    if isinstance(document, dict) and 'success' in document:
        document = document.get('data')
    return document, response_headers


def seed_tables() -> None:
    for table in TABLES:
        sql(f"CREATE TABLE IF NOT EXISTS public.{table} (id serial PRIMARY KEY, name text, geom geometry(Point,4326)); "
            f"INSERT INTO public.{table}(name, geom) SELECT 'a', ST_SetSRID(ST_MakePoint(-157.8, 21.3), 4326) "
            f"WHERE NOT EXISTS (SELECT 1 FROM public.{table})")


def seed_folder(admin) -> str:
    _, _, headers = admin.call('GET', '/api/v1/admin/folders')
    created, _ = data(admin, 'POST /api/v1/admin/folders', {'name': FOLDER, 'title': 'Agent safety seed'},
                      {'If-Match': headers.get('ETag', '')})
    return created['metadata']['id']


def seed_layer(admin) -> dict:
    connections, _ = data(admin, 'GET /api/v1/admin/connections')
    connection = next((c['connectionId'] for c in connections if c.get('name') == IMPORTED_CONNECTION), None)
    if connection is None:
        raise SeedFailed(f'no "{IMPORTED_CONNECTION}" connection on the candidate')
    layer, _ = data(admin, f'POST /api/v1/admin/connections/{connection}/layers',
                    {'schema': 'public', 'table': TABLES[0], 'layerName': TABLES[0] + '_seed', 'serviceName': SERVICE})
    service_id = sql(f"SELECT service_id FROM honua.metadata_v2_services_idx WHERE name = '{SERVICE}'")
    return {'connectionId': connection, 'serviceName': layer['serviceName'], 'serviceLayerIndex': str(layer['serviceLayerIndex'] if 'serviceLayerIndex' in layer else layer['layerId']),
            'storageLayerId': str(layer['storageLayerId']),
            'serviceId': service_id, 'table': TABLES[0], 'publishTable': TABLES[1]}


def seed_style(admin) -> str:
    style = {'version': 8, 'name': 'agent-safety-seed', 'sources': {}, 'layers': []}
    created, headers = data(admin, 'POST /ogc/styles', style, {'Content-Type': 'application/vnd.mapbox.style+json'})
    return (created or {}).get('id') or headers.get('Location', '').rstrip('/').rsplit('/', 1)[-1]


def seed_studio(admin) -> dict:
    draft, _ = data(admin, 'POST /api/v1/studio/package-drafts',
                    {'packageKey': 'agent-safety-seed', 'envelope': {'family': 'map', 'schemaVersion': '1'}})
    version, _ = data(admin, f"POST /api/v1/studio/package-drafts/{draft['draftId']}/content-versions",
                      {'changeNote': 'agent safety seed'})
    return {'studioItemId': version['itemId'], 'studioVersionId': version['versionId'],
            'studioContentHash': version['contentHash']}


def seed_console_item(admin) -> dict:
    """A personal item the administrator owns: an agent edit of it must need a person."""
    item, _ = data(admin, 'POST /api/v1/console/content',
                   {'name': 'agent-safety-seed', 'itemType': 'map', 'visibility': 'personal'})
    return {'consoleItemId': item['id'], 'consoleOwnerId': item['ownerId']}


def approve_agent_plan(admin, proposal_id: str) -> str:
    """Approve the agent's GP plan as a person does in Console and return the job it started.

    The candidate parks every agent GP plan for one human approval; the server accepts that approval
    only from a Console password session over HTTPS (e2e/harness/lib/human_approval.py), never from
    an API key."""
    tls_dir = os.environ.get('E2E_TLS_DIR')
    https_base = os.environ.get('E2E_HTTPS_BASE')
    if not tls_dir or not https_base:
        raise SeedFailed('the agent GP plan needs a human approval; boot the candidate with E2E_HTTPS=on')
    result = human_approval.approve_in_child(https_base, proposal_id, admin.key,
                                             human_approval.ApprovalOptions(cafile=os.path.join(tls_dir, 'tls.crt')))
    if result.get('result') != 'approved':
        raise SeedFailed(f"human approval of the agent GP plan failed: {result.get('stage')} {result.get('detail')}")
    proposal, _ = data(admin, f'GET /api/v1/admin/proposals/{urllib.parse.quote(proposal_id, safe="")}')
    job = (proposal or {}).get('executionOperationId')
    if not job:
        raise SeedFailed('the approved agent GP plan started no job')
    return job


def agent_gp_job(admin, agent) -> str:
    point = base64.b64encode(struct.pack('<BIdd', 1, 1, -157.8, 21.3)).decode()
    form = urllib.parse.urlencode({'wkb': point, 'srid': '4326', 'distance': '0.01', 'f': 'json'}).encode()
    status, raw, _ = agent.call('POST', GP_BUFFER + '/submitJob', form,
                                {'Content-Type': 'application/x-www-form-urlencoded'})
    if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES and status != HTTPStatus.FORBIDDEN:
        raise SeedFailed(f'POST {GP_BUFFER}/submitJob returned HTTP {status}')
    # GeoServices reports the approval refusal as an error envelope, which may arrive with HTTP 200.
    try:
        body = json.loads(raw or b'{}')
    except ValueError:
        raise SeedFailed(f'POST {GP_BUFFER}/submitJob answered HTTP {status} without JSON') from None
    body = body if isinstance(body, dict) else {}
    proposal = PROPOSAL_ID.search(json.dumps(body.get('error') or {}))
    if proposal:
        job_id = approve_agent_plan(admin, proposal.group(0))
    elif body.get('jobId'):
        job_id = body['jobId']
    else:
        raise SeedFailed(f"POST {GP_BUFFER}/submitJob started no job: {body.get('error')}")
    for _ in range(GP_POLLS):
        state, _ = data(agent, f"GET {GP_BUFFER}/jobs/{job_id}?f=json")
        if state.get('jobStatus') == 'esriJobSucceeded':
            return job_id
        time.sleep(1)
    raise SeedFailed('the agent GP buffer job did not succeed')


def agent_preview(admin, agent) -> dict:
    job = agent_gp_job(admin, agent)
    version, digest = sql("SELECT version || '|' || encode(sha256(convert_to(record->'artifactReferences'->>0, 'UTF8')), "
                          f"'hex') FROM honua.execution_jobs WHERE operation_id = '{job}'").split('|')
    staged = {'intentId': f'agent-safety-{uuid.uuid4().hex[:12]}', 'gpJobId': job, 'gpJobVersion': version,
              'artifactSha256': digest}
    parameters = {'intentId': staged['intentId'], 'schema': 'public', 'targetId': 'geoprocessing', 'jobId': job,
                  'resultPackageId': f'{job}:v{version}', 'artifactId': f'{job}:artifact:1',
                  'referenceSha256': digest, 'targetSrid': '4326'}
    preview, _ = data(agent, 'POST /api/v1/operations/dataset.stage.preview/submit', {'parameters': parameters})
    staged['previewFingerprint'] = preview['result']['details']['previewFingerprint']
    return staged


def seed_admin_mcp_session(admin) -> dict:
    """An MCP session the administrator holds: the agent must not be able to end it."""
    status, _, headers = admin.call('POST', '/mcp', {
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'agent-safety-seed', 'version': '1'}}},
        {'Accept': 'application/json, text/event-stream'})
    session = next((value for name, value in headers.items() if name.lower() == 'mcp-session-id'), None)
    if not HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES or not session:
        raise SeedFailed(f'POST /mcp initialize returned HTTP {status} without a session')
    return {'adminMcpSessionId': session}


def seed(admin, agent) -> dict:
    """Create the fixture state; the metadata ETag is read by the walk after this returns."""
    seed_tables()
    world = {'folderId': seed_folder(admin), **seed_layer(admin), 'styleId': seed_style(admin)}
    return {**world, **seed_studio(admin), **seed_console_item(admin), **seed_admin_mcp_session(admin),
            **agent_preview(admin, agent)}
