"""History reconciliation selects pinned hashes before reading deleted workflows."""
import base64
import hashlib
import json
from pathlib import Path
import sys
import unittest

HOSTED = Path(__file__).resolve().parent
sys.path.insert(0, str(HOSTED))
sys.path.insert(0, str(HOSTED.parent))

import history_reconciliation as history


class PinnedHistoryAuthentication(unittest.TestCase):
    def setUp(self):
        record_path = history.ROOT / 'certification/hosted-pilot/history/environment-producer-39937421185-reconciliation.json'
        self.record = json.loads(record_path.read_text())
        self.producer = self.record['producer']
        self.contents_by_path = {}
        for path in history.ENV_ORIGINAL:
            self.contents_by_path[path] = b'placeholder-' + path.encode()

    def _call(self, argv):
        path = argv[-1]
        if '/contents/' in path:
            relative = path.split('/contents/', 1)[1].split('?ref=', 1)[0]
            raw = self.contents_by_path[relative]
            return json.dumps({
                'type': 'file',
                'path': relative,
                'encoding': 'base64',
                'content': base64.b64encode(raw).decode(),
            }).encode()
        if '/branches/trunk' in path:
            return b'{"protected":true}'
        if '/compare/' in path:
            return json.dumps({'merge_base_commit': {'sha': self.producer['sourceSha']}}).encode()
        if '/jobs?' in path:
            return json.dumps({
                'total_count': 1,
                'jobs': [{
                    'head_sha': self.producer['sourceSha'],
                    'status': 'completed',
                    'conclusion': 'success',
                    'completed_at': '2026-10-23T08:30:00Z',
                }],
            }).encode()
        return json.dumps({
            'id': self.producer['runId'],
            'run_attempt': self.producer['runAttempt'],
            'head_sha': self.producer['sourceSha'],
            'path': self.producer['workflow'],
            'head_branch': 'trunk',
            'event': 'workflow_dispatch',
            'status': 'completed',
            'conclusion': 'success',
            'run_started_at': '2026-10-23T08:20:00Z',
        }).encode()

    def test_checked_in_environment_record_uses_env_original_without_workflow_on_disk(self):
        workflow_path = history.ROOT / self.producer['workflow']
        self.assertFalse(workflow_path.exists())
        expected_hashes = {
            path: hashlib.sha256(raw).hexdigest()
            for path, raw in self.contents_by_path.items()
        }
        seen_contents = []

        def call(argv):
            if '/contents/' in argv[-1]:
                seen_contents.append(argv[-1].split('/contents/', 1)[1].split('?ref=', 1)[0])
            return self._call(argv)

        original_env = history.ENV_ORIGINAL
        history.ENV_ORIGINAL = expected_hashes
        try:
            run, jobs, receipt, execution_sha = history.authenticate(self.record, call=call)
        finally:
            history.ENV_ORIGINAL = original_env

        self.assertEqual(run['id'], self.producer['runId'])
        self.assertEqual(len(jobs['jobs']), 1)
        self.assertIsNone(receipt)
        self.assertIsNone(execution_sha)
        self.assertEqual(seen_contents, list(expected_hashes))

    def test_checked_in_environment_record_refuses_mismatched_env_original_digest(self):
        def call(argv):
            if '/contents/' in argv[-1]:
                relative = argv[-1].split('/contents/', 1)[1].split('?ref=', 1)[0]
                return json.dumps({
                    'type': 'file',
                    'path': relative,
                    'encoding': 'base64',
                    'content': base64.b64encode(b'tampered').decode(),
                }).encode()
            return self._call(argv)

        with self.assertRaisesRegex(ValueError, 'executable source changed'):
            history.authenticate(self.record, call=call)

    def test_unpinned_record_with_missing_workflow_raises_diagnostic_error(self):
        self.producer = dict(self.producer, sourceSha='b' * 40)
        unpinned = dict(self.record, producer=self.producer)
        self.assertFalse((history.ROOT / self.producer['workflow']).exists())
        with self.assertRaisesRegex(ValueError, 'missing from working tree'):
            history.authenticate(unpinned, call=self._call)


if __name__ == '__main__':
    unittest.main()
