"""Adversarial checks for saved-plan identity and nonsecret evidence."""
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import deploy
import readiness


class SavedPlanContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tf = self.root / 'certification/hosted-pilot'
        self.tf.mkdir(parents=True)
        self.cfg = self.tf / 'deployments/pilot.tfvars.json'
        self.cfg.parent.mkdir()
        self.cfg.write_text('{}')
        (self.tf / '.terraform.lock.hcl').write_text('reviewed provider lock')
        self.work = self.root / 'private'
        self.work.mkdir()
        (self.work / 'saved.tfplan').write_bytes(b'saved binary plan with sensitive state')
        self.env = {
            'GITHUB_SHA': 'a' * 40, 'GITHUB_RUN_ID': '12', 'GITHUB_RUN_ATTEMPT': '2',
            'GITHUB_REPOSITORY': 'honua-io/honua-release', 'GITHUB_REF': 'refs/heads/trunk',
            'PILOT_PLAN_ATTEMPT': '1', 'PILOT_OPERATION': 'apply',
            'PILOT_BUDGET_VERSION_ID': 'owner-ledger-version', 'PILOT_BUDGET_SHA256': 'b' * 64,
        }
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, self.env, clear=True).start()
        patch.object(deploy, 'ROOT', self.root).start()
        patch.object(deploy, 'TF', self.tf).start()
        self.review = {
            'schema': 'honua.hosted-pilot-saved-plan/v1',
            'context': deploy.context() | {'GITHUB_RUN_ATTEMPT': '1'},
            'operation': 'apply', 'config_path': str(self.cfg.relative_to(self.root)),
            'config_sha256': deploy.digest(self.cfg), 'backend_sha256': 'backend',
            'root_path': 'certification/hosted-pilot',
            'lock_sha256': deploy.digest(self.tf / '.terraform.lock.hcl'),
            'plan_sha256': deploy.digest(self.work / 'saved.tfplan'),
            'budget': {'version_id': 'owner-ledger-version', 'sha256': 'b' * 64},
            'created_at': datetime.now(timezone.utc).isoformat(),
        }
        self.write_review()

    def write_review(self):
        deploy.private_json(self.work / 'review.json', self.review)
        os.environ['PILOT_REVIEW_SHA256'] = deploy.digest(self.work / 'review.json')

    def verify(self):
        deploy.verify(self.review, self.work, self.cfg, 'backend')

    def test_fresh_workload_admission_binds_two_independent_regional_keys(self):
        region, account = 'us-west-2', '123456789012'
        prefix = f'arn:aws:kms:{region}:{account}:key/'
        ring = prefix + 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        connection = prefix + 'mrk-' + 'c' * 32
        state = prefix + 'dddddddd-dddd-4ddd-8ddd-dddddddddddd'
        plan = prefix + 'eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'
        keys = {'key_ring_key_arn': ring, 'connection_key_arn': connection}
        base = {'name_prefix': 'honua-pilot-review', 'region': region,
                'expires_at': (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}
        bindings = {'PILOT_REGION': region, 'PILOT_ACCOUNT_ID': account,
                    'PILOT_STATE_KMS_ARN': state, 'PILOT_PLAN_KMS_ARN': plan}
        with patch.dict(os.environ, bindings), patch.object(deploy, 'run'):
            self.cfg.write_text(json.dumps(base | {'managed_key_custody': keys}))
            self.assertEqual(deploy.config(str(self.cfg)), self.cfg)
            for update in ({}, {'managed_key_custody': None}, {'managed_key_custody': []},
                           {'managed_key_custody': keys | {'unreviewed': ring}},
                           {'managed_key_custody': {'key_ring_key_arn': ring}},
                           *({'managed_key_custody': keys | {'connection_key_arn': other}}
                             for other in (ring, state, plan, None, ring.replace('key/', 'alias/'),
                                           ring.replace(region, 'us-east-1'),
                                           ring.replace(account, '000000000000'))),
                           *({'managed_key_custody': keys, name: 'retired'} for name in
                             ('operation_certificate_secret_arn', 'operation_certificate_kms_key_arn',
                              'redis_enabled', 'connection_encryption_master_key'))):
                with self.subTest(update=update), self.assertRaisesRegex(ValueError, 'custody'):
                    self.cfg.write_text(json.dumps(base | update))
                    deploy.config(str(self.cfg))
            for campaign in (False, True):
                with patch.object(deploy, 'CAMPAIGN', campaign):
                    for field, ref in (('audit_chain_kms_key_arn', ring),
                                       ('identity_secrets_kms_key_arn', connection),
                                       ('secret_kms_key_arns', [plan, ring])):
                        settings = {field: ref}
                        if campaign and field != 'audit_chain_kms_key_arn':
                            settings = {'application': settings}
                        with self.subTest(campaign=campaign, field=field), self.assertRaisesRegex(ValueError, 'custody'):
                            deploy.validate_managed_custody({'application': {}, 'managed_key_custody': keys} | settings)
            self.cfg.write_text(json.dumps(base))
            with patch.dict(os.environ, {'PILOT_OPERATION': 'destroy'}):
                self.assertEqual(deploy.config(str(self.cfg)), self.cfg)

    def test_apply_job_rerun_accepts_original_producing_attempt(self):
        self.verify()

    def test_refuses_substituted_binary_config_provider_and_review(self):
        for file in [self.work / 'saved.tfplan', self.cfg, self.tf / '.terraform.lock.hcl', self.work / 'review.json']:
            with self.subTest(file=file.name):
                original = file.read_bytes()
                file.write_bytes(original + b'tampered')
                with self.assertRaises(ValueError):
                    self.verify()
                file.write_bytes(original)

    def test_refuses_wrong_run_source_operation_and_attempt(self):
        for field, value in [('GITHUB_RUN_ID', '99'), ('GITHUB_SHA', 'f' * 40), ('GITHUB_REPOSITORY', 'attacker/fork'), ('PILOT_OPERATION', 'destroy'), ('PILOT_PLAN_ATTEMPT', '4')]:
            with self.subTest(field=field), patch.dict(os.environ, {field: value}):
                with self.assertRaises(ValueError):
                    self.verify()

    def test_refuses_expired_or_future_review_and_changed_backend(self):
        for offset in [-25, 1]:
            self.review['created_at'] = (datetime.now(timezone.utc) + timedelta(hours=offset)).isoformat()
            self.write_review()
            with self.assertRaises(ValueError):
                self.verify()
        self.review['created_at'] = datetime.now(timezone.utc).isoformat()
        self.review['backend_sha256'] = 'substituted-backend'
        self.write_review()
        with self.assertRaises(ValueError):
            self.verify()

    def test_review_does_not_include_terraform_values_or_outputs(self):
        plan = {'resource_changes': [{'address': 'aws_secretsmanager_secret_version.edge', 'change': {'actions': ['create'], 'before': {'secret_string': 'secret-before'}, 'after': {'secret_string': 'secret-after'}}}], 'planned_values': {'outputs': {'secret': 'secret-output'}}}
        encoded = json.dumps(deploy.summarize(plan))
        self.assertNotIn('secret-before', encoded)
        self.assertNotIn('secret-after', encoded)
        self.assertNotIn('secret-output', encoded)
        self.assertEqual(json.loads(encoded), [{'address': 'aws_secretsmanager_secret_version.edge', 'actions': ['create']}])

    def test_execution_failures_do_not_echo_sensitive_logs(self):
        from subprocess import CompletedProcess
        with patch('deploy.subprocess.run', return_value=CompletedProcess([], 1, b'SECRET-STDOUT', b'SECRET-STDERR')):
            with self.assertRaises(ValueError) as caught:
                deploy.run(['terraform', 'apply'])
        self.assertNotIn('SECRET', str(caught.exception))

    def test_campaign_root_cannot_apply_base_root_saved_plan(self):
        with patch.object(deploy, 'TF_ROOT', 'certification/hosted-pilot/campaign'):
            with self.assertRaisesRegex(ValueError, 'root_path'):
                self.verify()

    def test_campaign_backend_derives_separate_state_and_rejects_substituted_base_binding(self):
        env = {'PILOT_REGION': 'us-east-1', 'PILOT_ACCOUNT_ID': '123456789012',
            'PILOT_STATE_BUCKET': 'private-state', 'PILOT_STATE_KMS_ARN': 'arn:aws:kms:us-east-1:123456789012:key/1234',
            'PILOT_PLAN_BUCKET': 'private-plans', 'PILOT_PLAN_KMS_ARN': 'arn:aws:kms:us-east-1:123456789012:key/1234',
            'PILOT_STATE_KEY': 'honua/hosted-pilot/honua-pilot-bound/terraform.tfstate',
            'PILOT_BACKEND_ROLE_ARN': 'arn:aws:iam::123456789012:role/pilot-backend'}
        with patch.dict(os.environ, env), patch.object(deploy, 'CAMPAIGN', True):
            deploy.backend()
            actual = json.loads((self.tf / 'backend.tf.json').read_text())['terraform']['backend']['s3']
            self.assertEqual(actual['key'], 'honua/hosted-pilot/honua-pilot-bound/campaign.tfstate')
            with patch.dict(os.environ, {'PILOT_STATE_KEY': 'honua/hosted-pilot/honua-pilot-bound/campaign.tfstate'}):
                with self.assertRaisesRegex(ValueError, 'original reviewed base'):
                    deploy.backend()


class RefusalProbeContract(unittest.TestCase):
    def test_forged_request_still_requires_exact_oidc_pkce_login(self):
        login = 'https://pilot.auth.us-west-2.amazoncognito.com'
        location = login + '/oauth2/authorize?response_type=code&code_challenge_method=S256&state=x&nonce=y'
        with patch('readiness.get', return_value=(302, {'Location': location})) as request:
            readiness.refuse_console('https://console.example.invalid', login, forged=True)
        self.assertIn('Authorization', request.call_args.args[1])
        self.assertIn('X-Honua-Edge-Auth', request.call_args.args[1])

    def test_forged_identity_accepted_or_off_origin_redirect_is_failure(self):
        for result in [(200, {}), (302, {'Location': 'https://attacker.invalid/login'}), (302, {'Location': 'https://pilot.auth.us-west-2.amazoncognito.com/oauth2/authorize?response_type=code'})]:
            with self.subTest(result=result), patch('readiness.get', return_value=result):
                with self.assertRaises(ValueError):
                    readiness.refuse_console('https://console.example.invalid', 'https://pilot.auth.us-west-2.amazoncognito.com', forged=True)


if __name__ == '__main__':
    unittest.main()
