"""Offline retry tests for agent-map share-request pre-send vs post-send failures."""
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('native_map_run', Path(__file__).with_name('run.py'))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

_PLAYWRIGHT_STUB_JS = """
const fs = require('node:fs');
const scenario = process.env.STUB_SCENARIO;
const resp = (status, data) => ({ status: () => status, json: async () => data });
const locator = () => ({
  evaluate: async () => true,
  locator: () => locator(),
  fill: async () => {},
  click: async () => {},
  filter: () => ({ waitFor: async () => { if (scenario === 'post-send-fail') throw new Error('status timeout'); } }),
});
const conversation = {
  ...locator(),
  getByRole: (role, opts) => ({
    fill: async () => {},
    click: async () => { if (opts.name === 'Send') fs.writeFileSync(process.env.STUB_SEND_MARKER, 'clicked'); },
  }),
};
module.exports = {
  chromium: {
    launch: async () => ({
      close: async () => {},
      newContext: async () => ({
        newPage: async () => ({
          goto: async () => {},
          waitForFunction: async () => {},
          evaluate: async () => 'workspace-1',
          locator: (sel) => sel === '[data-agent-workspace]' ? conversation : locator(),
          request: {
            get: async (path) => {
              if (path === '/api/agent-workspace/session') {
                return resp(200, { authenticated: true, nativeAgentAvailable: false, principalId: 'operator-1', environmentId: 'env-1' });
              }
              if (path.startsWith('/api/processes/admin/proposals/')) {
                return resp(200, { proposalId: 'map-proposal-1', status: scenario === 'pending' ? 'AwaitingApproval' : 'Succeeded', requestedBy: 'agent-1', resolvedBy: 'approver-2' });
              }
              if (path.includes('/publish-requests/')) {
                return resp(200, { requestId: 'req-1', status: 'Accepted', intent: { route: '/maps/map-1', visibility: 'public' } });
              }
              if (path.includes('/package-drafts/')) {
                return resp(200, { itemId: 'item-1', generation: 1, envelope: { body: { ok: true } } });
              }
              return resp(404, {});
            },
          },
        }),
      }),
    }),
  },
  request: {
    newContext: async () => ({
      dispose: async () => {},
      get: async () => resp(200, { operationInstanceId: 'map-op-1', operationId: 'studio.content.create-publication-request', proposalId: 'map-proposal-1', status: 'Completed', resourceIds: { requestId: 'req-1' } }),
    }),
  },
};
"""


def _write_playwright_stub(console_root):
    pkg_dir = console_root / 'e2e/playwright/node_modules/@playwright/test'
    pkg_dir.mkdir(parents=True)
    (console_root / 'e2e/playwright/package.json').write_text('{"name":"stub","version":"1.0.0"}')
    (pkg_dir / 'package.json').write_text('{"name":"@playwright/test","main":"index.js"}')
    (pkg_dir / 'index.js').write_text(_PLAYWRIGHT_STUB_JS)


def _write_script_inputs(root, console_root, scenario, marker):
    final = {
        'proposalId': 'map-proposal-1', 'operationInstanceId': 'map-op-1',
        'itemId': 'item-1', 'versionId': 'version-2', 'route': '/maps/map-1',
        'workspaceId': 'workspace-1', 'reopenedDraftId': 'draft-final',
        'expectedRequestedBy': 'agent-1', 'body': {'ok': True},
    }
    first = {'service': {'serviceName': 'map-1'}}
    visual = {'principalId': 'operator-1', 'environmentId': 'env-1'}
    for name, data in (('final.json', final), ('first.json', first), ('visual.json', visual)):
        (root / name).write_text(json.dumps(data))
    env = {
        **os.environ,
        'STUB_SCENARIO': scenario,
        'STUB_SEND_MARKER': str(marker),
        'HONUA_AGENT_MAP_CONSOLE_ROOT': str(console_root),
        'HONUA_AGENT_MAP_FINAL_HANDOFF': str(root / 'final.json'),
        'HONUA_AGENT_MAP_INITIAL_HANDOFF': str(root / 'first.json'),
        'HONUA_AGENT_MAP_VISUAL_RECEIPT': str(root / 'visual.json'),
        'HONUA_AGENT_MAP_ORIGIN': 'http://127.0.0.1:8081',
        'HONUA_AGENT_MAP_SERVER_ORIGIN': 'http://127.0.0.1:8080',
        'HONUA_AGENT_MAP_OPERATOR_STATE': str(root / 'state.json'),
        'HONUA_AGENT_MAP_AGENT_KEY': 'test-key',
        'HONUA_AGENT_MAP_SERVICE_NAME': 'map-1',
        'HONUA_AGENT_MAP_SHARE_PROMPT': 'please share',
        'HONUA_AGENT_MAP_SHARE_REQUEST_RECEIPT': str(root / 'receipt.json'),
    }
    if scenario == 'missing-env':
        env.pop('HONUA_AGENT_MAP_CONSOLE_ROOT')
    return env


class AgentMapShareRequestRetryTests(unittest.TestCase):
    def _fixture(self, root):
        install = root / 'install'
        install.mkdir()
        (install / '.env').write_text('HONUA_AGENT_API_KEY=test-key\n')
        operator = root / 'operator.json'
        operator.write_text('{}')
        attempt = root / 'attempt'
        attempt.mkdir()
        for name in ('agent-map-visual.json', 'mcp.json'):
            (attempt / name).write_text('{}')
        final = {
            'proposalId': 'map-proposal-1',
            'operationInstanceId': 'map-op-1',
            'itemId': 'item-1',
            'versionId': 'version-2',
            'contentHash': 'c' * 64,
            'route': '/maps/map-1',
            'reopenedDraftId': 'draft-final',
            'workspaceId': 'workspace-1',
            'turnId': 'final-turn',
        }
        first = {
            'workspaceId': 'workspace-1',
            'turnId': 'map-turn',
            'service': {'serviceId': 'svc-1', 'serviceName': 'map-1', 'layerId': 42},
        }
        target = {
            'origins': {'console': 'http://127.0.0.1:8081', 'server': 'http://127.0.0.1:8080'},
            'nativeModelEnabled': 'false',
            'nativeGatewayConfigured': False,
        }
        state = {
            'conversationMode': 'external-agent',
            'installDirectory': str(install),
            'target': target,
            'stages': {'agentMapApproval': 'awaiting-separate-human-approval'},
            'agentMapFinish': final,
            'agentMap': first,
            'agentImportTask': {'ownerActorId': 'apikey:agent'},
            'agentMapVisual': {'principalId': 'operator-1', 'environmentId': 'env-1', 'turnId': 'visual-turn'},
            'agentMapVisualReceiptSha256': runner.sha256(attempt / 'agent-map-visual.json'),
            'mcpConfigSha256': runner.sha256(attempt / 'mcp.json'),
        }
        args = SimpleNamespace(
            operator_state=operator,
            origin='http://127.0.0.1:8081',
            server_origin='http://127.0.0.1:8080',
            console_root=root,
        )
        return args, state, attempt, target, first, final

    def _receipt(self, first, final):
        return {
            'status': 'human-sharing-turn-observed',
            'workspaceId': first['workspaceId'],
            'prompt': runner.map_share_prompt(first['service'], final),
            'principalId': 'operator-1',
            'environmentId': 'env-1',
            'turnId': 'share-turn',
            'serviceId': first['service']['serviceId'],
            'serviceName': first['service']['serviceName'],
            'layerId': first['service']['layerId'],
            'mapProposalId': final['proposalId'],
            'mapOperationInstanceId': final['operationInstanceId'],
            'mapItemId': final['itemId'],
            'mapVersionId': final['versionId'],
            'mapContentHash': final['contentHash'],
            'mapRequestedBy': 'apikey:agent',
            'mapApproverId': 'human-approver-2',
            'task': {'id': final['reopenedDraftId']},
        }

    def test_pre_send_refusal_stays_retriable_and_succeeds_after_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args, state, attempt, target, first, final = self._fixture(root)
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if len(calls) == 1:
                    return SimpleNamespace(returncode=runner.PRE_SEND_FAILURE_EXIT, stdout='', stderr='pending approval')
                runner.private_json(attempt / 'agent-map-share-request.json', self._receipt(first, final), new=True)
                return SimpleNamespace(returncode=0, stdout='', stderr='')

            with patch.object(runner, 'installed_target', return_value=target), \
                    patch.object(runner, 'require_private_source'), \
                    patch.object(runner, 'require_agent_map_approver'), \
                    patch.object(runner.subprocess, 'run', side_effect=fake_run):
                with self.assertRaises(runner.Blocked):
                    runner.phase_agent_map_share_request(args, state, {}, attempt)
                self.assertFalse(state['stages'].get('agentMapShareRequest'))
                self.assertEqual(state['lastAgentMapShareRequest'], 'pending-or-pre-send-failure')
                self.assertIn('blocker', state)
                runner.phase_agent_map_share_request(args, state, {}, attempt)
            self.assertEqual(state['stages']['agentMapShareRequest'], 'pass')
            self.assertEqual(state['stages']['agentMapApproval'], 'pass')
            self.assertNotIn('blocker', state)
            self.assertNotIn('lastAgentMapShareRequest', state)
            self.assertEqual(len(calls), 2)

    def test_missing_agent_key_or_node_refuses_before_started(self):
        for mode in ('missing-key', 'missing-node'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                args, state, attempt, target, _, _ = self._fixture(root)
                if mode == 'missing-key':
                    (Path(state['installDirectory']) / '.env').write_text('OTHER=value\n')
                with patch.object(runner, 'installed_target', return_value=target), \
                        patch.object(runner, 'require_private_source'), \
                        patch.object(runner.shutil, 'which', return_value=None if mode == 'missing-node' else '/usr/bin/node'):
                    with self.assertRaises(runner.Blocked):
                        runner.phase_agent_map_share_request(args, state, {}, attempt)
                self.assertNotIn('agentMapShareRequest', state['stages'])

    def test_post_send_failure_still_blocks_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args, state, attempt, target, _, _ = self._fixture(root)
            with patch.object(runner, 'installed_target', return_value=target), \
                    patch.object(runner, 'require_private_source'), \
                    patch.object(runner.subprocess, 'run',
                                 return_value=SimpleNamespace(returncode=1, stdout='', stderr='boom')):
                with self.assertRaises(runner.Blocked):
                    runner.phase_agent_map_share_request(args, state, {}, attempt)
                self.assertEqual(state['stages']['agentMapShareRequest'], 'blocked')
                with self.assertRaises(runner.Blocked):
                    runner.phase_agent_map_share_request(args, state, {}, attempt)

    def test_share_request_script_distinguishes_pre_send_and_post_send_failures(self):
        script = Path(__file__).with_name('agent-map-share-request.mjs')
        for scenario, expected_code, expect_clicked in (
            ('pending', 75, False),
            ('missing-env', 75, False),
            ('post-send-fail', 1, True),
        ):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                console_root = root / 'console'
                _write_playwright_stub(console_root)
                marker = root / 'sent'
                env = _write_script_inputs(root, console_root, scenario, marker)
                result = subprocess.run(['node', str(script)], env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode, expected_code, result.stderr)
                self.assertEqual(marker.exists(), expect_clicked)


if __name__ == '__main__':
    unittest.main()
