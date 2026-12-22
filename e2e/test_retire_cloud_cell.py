"""Original run/state identity controls; these tests do not delete infrastructure."""
import copy
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
from botocore.exceptions import ClientError

from retire_cloud_cell import RecoveryRefused, compute_absence, original_request, verify_handoff, perform, preflight


@pytest.mark.parametrize("failure", [None, "apply", "absence", "seal"])
def test_ordinary_retirement_retains_original_key_and_reseals_actual_state(tmp_path, monkeypatch, failure):
    import normal_cell_retirement as normal
    import run_cloud

    root = tmp_path / "iac/infrastructure/terraform/examples/aws-serverless"
    root.mkdir(parents=True)
    (root / "terraform.tfstate").write_text('original private state')
    evidence = tmp_path / "evidence"
    for key, value in {"GITHUB_REF": "refs/heads/trunk", "GITHUB_REPOSITORY": "honua-io/honua-release",
                       "GITHUB_RUN_ID": "12345", "GITHUB_RUN_ATTEMPT": "2", "HONUA_IAC_DIR": str(tmp_path/'iac'),
                       "HONUA_SERVERLESS_RETIREMENT_HELPER": str(tmp_path/'reviewed-helper.py')}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(run_cloud.cloud_journey, "cell_dir", lambda _: evidence)
    monkeypatch.setattr(normal, "private_retirement_directory", lambda *_: None)
    actual = Mock()
    actual.client.return_value.get_caller_identity.return_value = {"Account": "585192672263"}
    target = SimpleNamespace(run_id="12345", region="us-east-1", _cell_dns_leftovers=Mock())
    variables = ["-var=name_prefix=original"]
    def apply(_root, _module, **kwargs):
        assert kwargs['variables'] == variables and kwargs['cell'] == 'aws-serverless/postgresql'
        assert kwargs['run_id'] == '12345'
        (root / "terraform.tfstate").write_text('updated private state')
        if failure == 'apply':
            raise ValueError('private diagnostic must not be published')
        return {'terraformRetired': True, 'destroyCount': 126, 'planSha256': 'a'*64}
    def absence(*_):
        if failure == 'absence':
            raise ValueError('native resource remains')
        return {'resources': [{'absent': True}], 'pendingSecretDeletion': ['original-secret']}
    monkeypatch.setattr(normal, 'compute_absence', absence)
    sealed = []
    def seal(_root, destination, name):
        sealed.append((name, (root/'terraform.tfstate').read_text()))
        if failure == 'seal':
            raise ValueError('sealing failed')
        destination.write_bytes(b'encrypted ciphertext fixture')
        return 'b'*64
    def execute():
        normal.retire(target, root, variables, loader=lambda _: SimpleNamespace(retire=apply),
                      session=actual, sealer=seal)
    if failure:
        with pytest.raises(ValueError):
            execute()
    else:
        execute()
    receipt = json.loads((evidence/'cell-retirement.json').read_text())
    assert receipt == target.retirement_receipt
    assert receipt['originalStateKeyRetained'] is True and receipt['costReconciled'] is False
    assert receipt['recoveryStateSealed'] is (failure != 'seal')
    assert sealed == [(run_cloud.state_secret_name('aws-serverless/postgresql')+'-retirement-12345-2', 'updated private state')]
    assert 'private diagnostic' not in json.dumps(receipt) and 'private state' not in json.dumps(receipt)
    assert receipt['status'] == ('incomplete' if failure else 'compute-retired-cost-and-recovery-pending')


def test_ordinary_retirement_refuses_an_unreviewed_helper_before_import(tmp_path):
    from normal_cell_retirement import load_helper
    source = tmp_path/'helper.py'
    source.write_text('raise RuntimeError("must never import")')
    with pytest.raises(RecoveryRefused, match='exact reviewed'):
        load_helper(source)


def test_ordinary_retirement_refuses_nontrunk_before_aws_or_state_writes(monkeypatch, tmp_path):
    from normal_cell_retirement import retire
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/unreviewed')
    loader, sealer, session = Mock(), Mock(), Mock()
    with pytest.raises(RecoveryRefused, match='original protected'):
        retire(SimpleNamespace(run_id='12345'), tmp_path, [],
               loader=loader, sealer=sealer, session=session)
    loader.assert_not_called()
    sealer.assert_not_called()
    session.client.assert_not_called()


class RecoveryBindingTests(unittest.TestCase):
    def setUp(self):
        self.metadata = {"id": 39911551529, "run_attempt": 1, "repository":{"full_name":"honua-io/honua-release"},
                         "path":".github/workflows/e2e-cloud-aws.yml", "head_branch":"trunk", "event":"workflow_dispatch",
                         "status":"completed", "head_sha":"a"*40}
        self.manifest = (b'components:\n  honua-iac:\n    repository: https://github.com/honua-io/honua-iac\n'
                         b'    sha: "' + b'b'*40 + b'"\n')

    def request(self):
        return original_request(self.metadata, self.manifest, run_id="39911551529", attempt="1")

    def test_original_completed_run_and_exact_manifest_are_bound(self):
        request = self.request()
        verify_handoff(request, {**request, "target":"aws-serverless", "provisionAttempted":True,
                                 "startedAt":"2026-10-23T06:28:53Z"})
        self.assertEqual(request["artifactSuffix"], "aws-serverless-postgresql-1")

    def test_running_fork_wrong_attempt_and_wrong_workflow_refuse(self):
        for patch in ({"status":"in_progress"}, {"head_branch":"feature"}, {"run_attempt":2},
                      {"repository":{"full_name":"someone/fork"}}, {"path":".github/workflows/arbitrary.yml"},
                      {"event":"pull_request"}, {"head_sha":"trunk"}):
            saved = copy.deepcopy(self.metadata)
            self.metadata.update(patch)
            with self.subTest(patch=patch), self.assertRaises(RecoveryRefused):
                self.request()
            self.metadata = saved

    def test_non_trunk_dispatch_fails_before_any_remote_call(self):
        command = Mock(side_effect=AssertionError('non-trunk must not contact remote services'))
        with patch.dict(os.environ,{'GITHUB_REF':'refs/heads/feature'}), self.assertRaisesRegex(RecoveryRefused,'on trunk'):
            preflight(SimpleNamespace(),run=command)
        command.assert_not_called()

    def test_stale_candidate_or_foreign_cell_cannot_authorize_cleanup(self):
        request = self.request()
        handoff = {**request, "target":"aws-serverless", "provisionAttempted":True, "startedAt":"2026-10-23T06:28:53Z"}
        for key in ("runId", "runAttempt", "cell", "candidateDigest"):
            with self.subTest(key=key), self.assertRaises(RecoveryRefused):
                verify_handoff(request, {**handoff,key:"different"})

    def test_native_absence_keeps_pending_secret_recovery_explicit(self):
        session = Mock()
        session.client.return_value.get_function.side_effect = ClientError(
            {'Error': {'Code': 'ResourceNotFoundException'}}, 'GetFunction')
        session.client.return_value.describe_secret.return_value = {'DeletedDate':datetime(2026,10,23,tzinfo=timezone.utc)}
        observed = compute_absence({'resources':[
            {'type':'aws_lambda_function','id':'original','address':'module.honua.aws_lambda_function.this'},
            {'type':'aws_secretsmanager_secret','id':'original-secret','address':'module.honua.aws_secretsmanager_secret.runtime_settings'}]},session)
        self.assertEqual(len(observed['resources']),1)
        self.assertTrue(observed['resources'][0]['absent'])
        self.assertEqual(observed['pendingSecretDeletion'][0]['arn'],'original-secret')

    def test_unreadable_or_still_present_compute_cannot_be_called_absent(self):
        record={'resources':[{'type':'aws_lambda_function','id':'original','address':'owned'}]}
        session=Mock()
        session.client.return_value.get_function.side_effect=ClientError({'Error':{'Code':'AccessDeniedException'}},'GetFunction')
        with self.assertRaises(ClientError):
            compute_absence(record,session)
        session.client.return_value.get_function.side_effect=None
        session.client.return_value.get_function.return_value={'Configuration':{'FunctionName':'original'}}
        with self.assertRaises(RecoveryRefused):
            compute_absence(record,session)

    def test_active_secret_cannot_be_reported_as_pending_deletion(self):
        session=Mock()
        session.client.return_value.describe_secret.return_value={'Name':'original-secret'}
        with self.assertRaises(RecoveryRefused):
            compute_absence({'resources':[{'type':'aws_secretsmanager_secret','id':'original-secret','address':'owned'}]},session)

    def test_recovery_preserves_original_key_and_seals_private_diagnostics_on_success_or_failure(self):
        import run_cloud
        import cost_meter
        import targets.terraform_target
        for failed in (False, True):
            with self.subTest(failed=failed), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                iac = base / 'iac'
                root = iac / 'infrastructure/terraform/examples/aws-serverless'
                root.mkdir(parents=True)
                output = base / 'output'
                output.mkdir()
                handoff = base / 'handoff'
                handoff.mkdir()
                request = self.request()
                (output / 'request.json').write_text(json.dumps(request))
                (output / 'original-platform-manifest.yaml').write_bytes(self.manifest)
                (handoff / 'provision.json').write_text(json.dumps({**request, 'target':'aws-serverless',
                    'provisionAttempted':True, 'startedAt':'2026-10-23T06:28:53Z'}))
                args = SimpleNamespace(directory=output, original_run=request['runId'], original_attempt='1',
                    handoff=handoff, iac=iac, helper=base/'helper.py', bundle=base/'state.enc',
                    account_id='585192672263')
                target = Mock()
                target._iac_root.return_value = root
                target._read_transition_vars.return_value = ['-var=name_prefix=original']
                session = Mock()
                sts_client = Mock()
                sts_client.get_caller_identity.return_value = {'Account': args.account_id}
                lambda_client = Mock()
                lambda_client.get_function.side_effect = ClientError(
                    {'Error': {'Code': 'ResourceNotFoundException'}}, 'GetFunction')
                clients = {'sts': sts_client, 'lambda': lambda_client}
                session.client.side_effect = lambda service: clients.get(service, Mock())
                helper = Mock()
                helper.retire.return_value = {
                    'terraformRetired': True, 'destroyCount': 126, 'planSha256': 'c'*64,
                    'resources': [{'address': 'aws_lambda_function.this', 'type': 'aws_lambda_function', 'id': 'honua-cell-fn'}],
                }
                if failed:
                    helper.retire.side_effect = RecoveryRefused('retained failure')
                state = {'resources':[
                    {'mode':'managed','type':'aws_lambda_function','name':'this','instances':[{'attributes':{
                        'image_uri':'candidate-lambda', 'architectures':['arm64'],
                        'tags_all':{'honua-release:cost-ceiling-usd':'20'}}}]},
                    {'mode':'managed','type':'aws_batch_job_definition','name':'gp','instances':[{'attributes':{
                        'container_properties':json.dumps({'image':'candidate-batch'})}}]}]}

                def open_original(*_):
                    (root / 'terraform.tfstate').write_text(json.dumps(state))

                def command(argv, **kwargs):
                    if argv[:2] == ['gh','api']:
                        return subprocess.CompletedProcess(argv,0,json.dumps(self.metadata),'')
                    if argv[0] == 'git':
                        result = str(iac / '.git/info/exclude') if '--git-path' in argv else request['iacSource']
                        return subprocess.CompletedProcess(argv,0,result,'')
                    self.assertEqual(argv[:3],['terraform',f'-chdir={root}','init'])
                    return subprocess.CompletedProcess(argv,0,'private-init-diagnostic','')

                def seal(updated_root, bundle, key):
                    self.assertEqual(updated_root,root)
                    self.assertIn('-retirement-999-1',key)
                    private = root / '.release-cell-retirement'
                    self.assertEqual((private / 'terraform-init.log').read_text(),'private-init-diagnostic')
                    self.assertEqual(private.stat().st_mode & 0o777,0o700)
                    self.assertEqual((private/'terraform-init.log').stat().st_mode & 0o777,0o600)
                    self.assertIn('**/.release-cell-retirement/',(iac/'.git/info/exclude').read_text())
                    bundle.write_bytes(b'ciphertext-only')
                    return 'd'*64

                with patch.dict(os.environ,{'GITHUB_REF':'refs/heads/trunk','GITHUB_RUN_ID':'999',
                        'GITHUB_RUN_ATTEMPT':'1'},clear=True), \
                     patch('retire_cloud_cell.subprocess.run',side_effect=command), \
                     patch('boto3.Session',return_value=session), \
                     patch.object(targets.terraform_target,'serverless',return_value=target), \
                     patch('retire_cloud_cell.importlib.util.module_from_spec',return_value=helper), \
                     patch('retire_cloud_cell.importlib.util.spec_from_file_location',return_value=Mock()), \
                     patch.object(run_cloud,'open_state',side_effect=open_original) as opened, \
                     patch.object(run_cloud,'seal_state',side_effect=seal) as sealed, \
                     patch.object(run_cloud,'forget_secret',side_effect=AssertionError('original key must remain')), \
                     patch.object(cost_meter,'cell_cost',side_effect=RuntimeError('meter unavailable')), \
                     patch('retire_cloud_cell.compute_absence',wraps=compute_absence) as absence:
                    if failed:
                        with self.assertRaisesRegex(RecoveryRefused,'retained failure'):
                            perform(args)
                        absence.assert_not_called()
                    else:
                        perform(args)
                        absence.assert_called_once()
                    opened.assert_called_once()
                    sealed.assert_called_once()
                    self.assertNotEqual(opened.call_args.args[2],sealed.call_args.args[2])
                    self.assertEqual(os.environ['GITHUB_RUN_ID'],'999')
                receipt = json.loads((output/'receipt.json').read_text())
                self.assertTrue(receipt['originalStateKeyRetained'])
                self.assertTrue(receipt['recoveryStateSealed'])
                self.assertFalse(receipt['costReconciled'])
                self.assertEqual(receipt['costBeforeRetirement']['status'],'unavailable')
                self.assertEqual(receipt['status'],'incomplete' if failed else 'compute-retired-cost-and-recovery-pending')
                if not failed:
                    self.assertEqual(receipt['nativeAbsence']['resources'],
                                     [{'address': 'aws_lambda_function.this', 'type': 'aws_lambda_function', 'absent': True}])
                self.assertNotIn('private-init-diagnostic',(output/'receipt.json').read_text())


    def test_retained_state_recovery_runs_end_to_end_through_perform(self):
        # Review of #972: the persisted request carries `retainedState`, which original_request()
        # never produces; the re-verification of the original run must still match.
        import hashlib
        import run_cloud
        import cost_meter
        import targets.terraform_target
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            iac = base / 'iac'
            root = iac / 'infrastructure/terraform/examples/aws-serverless'
            root.mkdir(parents=True)
            output = base / 'output'
            output.mkdir()
            request = self.request()
            # Secrets Manager key *names* (no secret values); literal prefix, asserted equal below.
            key = 'honua-cloud-cell-state/' + request['runId'] + '-1-aws-serverless-postgresql'
            self.assertTrue(key.startswith(run_cloud.STATE_SECRET_PREFIX))
            retained_key = key + '-retirement-555-1'
            request['retainedState'] = {'stateRun': '555', 'stateRunAttempt': '1',
                                        'stateArtifact': 'cell-retirement-' + request['runId'] + '-1-off-1',
                                        'statePath': '.'}
            (output / 'request.json').write_text(json.dumps(request))
            (output / 'original-platform-manifest.yaml').write_bytes(self.manifest)
            bundle = base / 'state-recovery.enc'
            bundle.write_bytes(b'retained ciphertext fixture')
            retained = base / 'receipt.json'
            retained.write_text(json.dumps({'runId': request['runId'], 'runAttempt': '1', 'cell': request['cell'],
                'recoveryRunId': '555', 'recoveryRunAttempt': '1', 'terraformRetired': False,
                'recoveryStateSealed': True, 'recoveryStateKey': retained_key,
                'recoveryStateSha256': hashlib.sha256(bundle.read_bytes()).hexdigest()}))
            args = SimpleNamespace(directory=output, original_run=request['runId'], original_attempt='1',
                handoff=None, retained_receipt=retained, state_run='555', iac=iac,
                helper=base/'helper.py', bundle=bundle, account_id='585192672263')
            target = Mock()
            target._iac_root.return_value = root
            target._read_transition_vars.return_value = ['-var=name_prefix=original']
            session = Mock()
            sts_client = Mock()
            sts_client.get_caller_identity.return_value = {'Account': args.account_id}
            sts_client.get_paginator.return_value.paginate.return_value = []
            secrets_client = Mock()
            secrets_client.get_paginator.return_value.paginate.return_value = [{'SecretList': [
                {'Name': key + '-retirement-' + request['runId'] + '-1',
                 'CreatedDate': datetime(2026, 10, 24, tzinfo=timezone.utc)},
                {'Name': retained_key, 'CreatedDate': datetime(2026, 10, 25, tzinfo=timezone.utc)}]}]
            lambda_client = Mock()
            lambda_client.get_function.side_effect = ClientError(
                {'Error': {'Code': 'ResourceNotFoundException'}}, 'GetFunction')
            clients = {'sts': sts_client, 'secretsmanager': secrets_client, 'lambda': lambda_client}
            session.client.side_effect = lambda service: clients.get(service, Mock())
            helper = Mock()
            helper.retire.return_value = {
                'terraformRetired': True, 'destroyCount': 126, 'planSha256': 'c'*64,
                'resources': [{'address': 'aws_lambda_function.this', 'type': 'aws_lambda_function', 'id': 'honua-cell-fn'}],
            }
            state = {'resources': [
                {'mode': 'managed', 'type': 'aws_lambda_function', 'name': 'this', 'instances': [{'attributes': {
                    'image_uri': 'candidate-lambda', 'architectures': ['x86_64'],
                    'tags_all': {'honua-release:cost-ceiling-usd': '20'}}}]},
                {'mode': 'managed', 'type': 'aws_batch_job_definition', 'name': 'gp', 'instances': [{'attributes': {
                    'container_properties': json.dumps({'image': 'candidate-batch'})}}]}]}

            def open_retained(*_):
                (root / 'terraform.tfstate').write_text(json.dumps(state))

            def command(argv, **kwargs):
                if argv[:2] == ['gh', 'api']:
                    return subprocess.CompletedProcess(argv, 0, json.dumps(self.metadata), '')
                if argv[0] == 'git':
                    result = str(iac / '.git/info/exclude') if '--git-path' in argv else request['iacSource']
                    return subprocess.CompletedProcess(argv, 0, result, '')
                return subprocess.CompletedProcess(argv, 0, 'init', '')

            def seal(_root, destination, name):
                destination.write_bytes(b'ciphertext-only')
                return 'd'*64

            with patch.dict(os.environ, {'GITHUB_REF': 'refs/heads/trunk', 'GITHUB_RUN_ID': '999',
                    'GITHUB_RUN_ATTEMPT': '1'}, clear=True), \
                 patch('retire_cloud_cell.subprocess.run', side_effect=command), \
                 patch('boto3.Session', return_value=session), \
                 patch.object(targets.terraform_target, 'serverless', return_value=target), \
                 patch('retire_cloud_cell.importlib.util.module_from_spec', return_value=helper), \
                 patch('retire_cloud_cell.importlib.util.spec_from_file_location', return_value=Mock()), \
                 patch.object(run_cloud, 'open_state', side_effect=open_retained) as opened, \
                 patch.object(run_cloud, 'seal_state', side_effect=seal), \
                 patch.object(cost_meter, 'cell_cost', side_effect=RuntimeError('no handoff')):
                perform(args)
                self.assertEqual(opened.call_args.args[1:], (bundle, retained_key))
                helper.retire.assert_called_once()
            receipt = json.loads((output / 'receipt.json').read_text())
            self.assertEqual(receipt['status'], 'compute-retired-cost-and-recovery-pending')
            self.assertEqual(receipt['retainedStateKey'], retained_key)
            self.assertEqual(receipt['costBeforeRetirement']['status'], 'unavailable')


if __name__ == "__main__":
    unittest.main()


# ── Teardown helper pin and retained-state recovery (stranded Lambda cells, 2026-10-23..25) ────────

def _retirement_helper_ref(workflow):
    import yaml
    jobs = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows" / workflow).read_text())["jobs"]
    refs = [step["with"]["ref"] for job in jobs.values() for step in job.get("steps", [])
            if step.get("with", {}).get("path") == "_retirement-tools"]
    assert len(refs) == 1, workflow
    return refs[0]


def test_manual_recovery_keeps_a_pinned_helper_after_producers_are_retired():
    import re
    import yaml
    root = Path(__file__).resolve().parents[1] / ".github/workflows"
    cell = yaml.safe_load((root / "e2e-cloud-aws-cell.yml").read_text())
    assert set(cell["jobs"]) == {"retired"}
    assert "_retirement-tools" not in json.dumps(cell["jobs"])
    assert re.fullmatch(r"[0-9a-f]{40}", _retirement_helper_ref("cloud-cell-retirement.yml"))


def _request(run_id="111", attempt="1"):
    return {"runId": run_id, "runAttempt": attempt, "cell": "aws-serverless/postgresql"}


def test_retained_state_from_the_original_run_names_its_gate_report_evidence():
    from retire_cloud_cell import retained_state_source
    assert retained_state_source(_request(), "111", {}) == {
        "stateRun": "111", "stateRunAttempt": "1",
        "stateArtifact": "e2e-cloud-aws-gate-report-aws-serverless-postgresql",
        "statePath": "cloud-evidence/111/1/aws-serverless/postgresql"}


def test_retained_state_from_a_recovery_run_must_be_a_completed_trunk_recovery():
    from retire_cloud_cell import retained_state_source
    good = {"id": 222, "run_attempt": 2, "repository": {"full_name": "honua-io/honua-release"},
            "path": ".github/workflows/cloud-cell-retirement.yml", "head_branch": "trunk",
            "event": "workflow_dispatch", "status": "completed"}
    assert retained_state_source(_request(), "222", good)["stateArtifact"] == "cell-retirement-111-1-2"
    for change in ({"status": "in_progress"}, {"head_branch": "fork"}, {"path": ".github/workflows/e2e-cloud-aws.yml"},
                   {"id": 333}, {"repository": {"full_name": "someone/else"}}):
        with pytest.raises(RecoveryRefused):
            retained_state_source(_request(), "222", {**good, **change})


def test_retained_receipt_must_bind_cell_unretired_state_key_and_bundle():
    from retire_cloud_cell import verify_retained_receipt
    source = {"stateRun": "222", "stateRunAttempt": "1"}
    key = "honua-cloud-cell-state/111-1-aws-serverless-postgresql-retirement-222-1"
    receipt = {**_request(), "recoveryRunId": "222", "recoveryRunAttempt": "1", "terraformRetired": False,
               "recoveryStateSealed": True, "recoveryStateKey": key, "recoveryStateSha256": "c" * 64}
    verify_retained_receipt(_request(), source, receipt, "c" * 64, key)
    for change in ({"cell": "aws-ecs/postgresql"}, {"runId": "999"}, {"recoveryRunId": "223"},
                   {"terraformRetired": True}, {"recoveryStateSealed": False},
                   {"recoveryStateKey": key.replace("222", "223")}, {"recoveryStateSha256": "d" * 64}):
        with pytest.raises(RecoveryRefused):
            verify_retained_receipt(_request(), source, {**receipt, **change}, "c" * 64, key)


def test_only_the_newest_sealing_key_of_a_cell_may_be_recovered():
    from retire_cloud_cell import latest_sealing_key
    original = "honua-cloud-cell-state/111-1-aws-serverless-postgresql"
    rows = [{"Name": original + "-retirement-111-1", "CreatedDate": datetime(2026, 10, 24, tzinfo=timezone.utc)},
            {"Name": original + "-retirement-222-1", "CreatedDate": datetime(2026, 10, 25, tzinfo=timezone.utc)},
            {"Name": original + "-app-key", "CreatedDate": datetime(2026, 10, 26, tzinfo=timezone.utc)}]
    client = Mock()
    client.get_paginator.return_value.paginate.return_value = [{"SecretList": rows}]
    assert latest_sealing_key(original, client) == original + "-retirement-222-1"
    client.get_paginator.return_value.paginate.return_value = [{"SecretList": rows[2:]}]
    with pytest.raises(RecoveryRefused):
        latest_sealing_key(original, client)
    deleted = [{**rows[1], "DeletedDate": datetime(2026, 10, 26, tzinfo=timezone.utc)}]
    client.get_paginator.return_value.paginate.return_value = [{"SecretList": deleted}]
    with pytest.raises(RecoveryRefused):
        latest_sealing_key(original, client)
