"""Pagination tests for custody completion recovery observation."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HOSTED = Path(__file__).resolve().parent
sys.path.insert(0, str(HOSTED))
sys.path.insert(0, str(HOSTED.parent))

import custody_completion
import deploy
import history_reconciliation


class CustodyCompletionPagination(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.work = Path(self.temp.name)
        self.configuration = {'name_prefix': 'honua-pilot-fixture'}
        self.binding = {'bucket': 'fixture-bucket', 'kms_key_id': 'kms-fixture-key'}
        self.original = {'run_id': '99', 'identity': {}}
        self.base = custody_completion.prefix(self.configuration, self.original)

    def _receipt_bytes(self, run_id):
        return (
            '{"schema":"honua.hosted-pilot-custody-applied/v1",'
            f'"original_creation":{{"run_id":"99","identity":{{}}}},'
            f'"review":{{"run_id":"{run_id}","run_attempt":"1","foundation_source_sha":"{"a"*40}"}}}}'
        ).encode()

    def _object_digest(self, payload):
        path = self.work / 'digest-source.json'
        path.write_bytes(payload)
        return deploy.digest(path)

    def test_single_non_truncated_page_passes_no_paginate(self):
        calls = []

        def aws(*args):
            calls.append(args)
            return {'Contents': [], 'IsTruncated': False}

        with self.assertRaisesRegex(ValueError, 'authenticated successful custody recovery required'):
            custody_completion.observe_successful_recovery(
                self.configuration, self.binding, self.original, self.work, aws=aws,
            )
        self.assertEqual(len(calls), 1)
        self.assertIn('--no-paginate', calls[0])

    def test_paginated_listing_follows_continuation_token_across_pages(self):
        payloads = {}
        keys = []
        for run_id in ('101', '102'):
            payload = self._receipt_bytes(run_id)
            key = self.base + self._object_digest(payload) + '.json'
            payloads[key] = payload
            keys.append(key)

        list_calls = []
        head_keys = []

        def aws(*args):
            if args[:2] == ('s3api', 'list-objects-v2'):
                list_calls.append(args)
                if '--continuation-token' not in args:
                    return {
                        'Contents': [{'Key': keys[0]}],
                        'IsTruncated': True,
                        'NextContinuationToken': 'page-2-token',
                    }
                self.assertEqual(args[args.index('--continuation-token') + 1], 'page-2-token')
                return {'Contents': [{'Key': keys[1]}], 'IsTruncated': False}
            if args[:2] == ('s3api', 'head-object'):
                key = args[args.index('--key') + 1]
                head_keys.append(key)
                return {
                    'VersionId': 'ver-1',
                    'ContentLength': len(payloads[key]),
                    'ServerSideEncryption': 'aws:kms',
                    'SSEKMSKeyId': self.binding['kms_key_id'],
                }
            if args[:2] == ('s3api', 'get-object'):
                key = args[args.index('--key') + 1]
                Path(args[-1]).write_bytes(payloads[key])
                return {'VersionId': 'ver-1'}
            raise AssertionError(args)

        def call(argv):
            path = argv[-1]
            if '/artifacts?' in path:
                return json.dumps({
                    'total_count': 2,
                    'artifacts': [
                        {'id': 1, 'name': 'hosted-pilot-custody-applied-102-1', 'digest': 'sha256:' + 'b' * 64},
                        {'id': 2, 'name': 'hosted-pilot-phase-review-102-1-custody-only', 'digest': 'sha256:' + 'c' * 64},
                    ],
                }).encode()
            run_id = int(path.split('/runs/')[1].split('/')[0])
            conclusion = 'failure' if run_id == 101 else 'success'
            return json.dumps({
                'id': run_id,
                'run_attempt': 1,
                'head_sha': 'a' * 40,
                'path': '.github/workflows/hosted-pilot-bootstrap.yml',
                'event': 'workflow_dispatch',
                'head_branch': 'trunk',
                'status': 'completed',
                'conclusion': conclusion,
            }).encode()

        with patch.object(history_reconciliation, 'native_artifact', return_value=json.loads(payloads[keys[1]])), \
                patch.object(history_reconciliation, 'authenticate', return_value=({}, {}, {}, None)):
            result = custody_completion.observe_successful_recovery(
                self.configuration, self.binding, self.original, self.work, aws=aws, call=call,
            )
        self.assertEqual(len(list_calls), 2)
        self.assertTrue(all('--no-paginate' in args for args in list_calls))
        self.assertEqual(head_keys, keys)
        self.assertEqual(result['successful_recovery']['producer']['runId'], 102)
        self.assertEqual([item['producer']['runId'] for item in result['retained_unsuccessful_completions']], [101])
        self.assertTrue((self.work / 'original-successful-custody.json').exists())

    def test_missing_is_truncated_remains_incomplete(self):
        with self.assertRaisesRegex(ValueError, 'custody completion inventory incomplete'):
            custody_completion.observe_successful_recovery(
                self.configuration, self.binding, self.original, self.work,
                aws=lambda *args: {'Contents': []},
            )


if __name__ == '__main__':
    unittest.main()
