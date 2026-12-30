"""The qualification package has to be the customer package with exactly the installer's own gate changes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

import installer_package as pkg
import verify_qualification_package as subject

ROOT = Path(__file__).resolve().parents[1]
VERSION = '2026.1-rc.3'
HOST = 'https://packages.example.test/templates'
# Stands in for the installer's scripts: the first replaces a policy, the second adds a parameter.
PREPARE = '''
import json, yaml
def prepare_qualification_template(text):
    template = yaml.safe_load(text)
    template['Resources']['Trail']['DeletionPolicy'] = 'Delete'
    return json.dumps(template)
'''
FAULTS = '''
import json
def add(text):
    template = json.loads(text)
    template['Parameters']['QualificationFault'] = {'Type': 'String', 'Default': 'None'}
    return json.dumps(template)
'''


def _template(version=VERSION):
    prefix = f'{HOST}/{version}/'
    return {'Mappings': {'Published': {
                'Release': {'Version': version}, 'Watchdog': {'Url': f'{prefix}watchdog.zip', 'Sha256': '1'},
                'Console': {'Url': f'{prefix}console.zip'},
                'ConnectionRole': {'TemplateUrl': f'{prefix}connection-role.yaml'}}},
            'Parameters': {'Size': {'Type': 'Number', 'Default': 1}},
            'Resources': {'Trail': {'Type': 'AWS::CloudTrail::Trail', 'DeletionPolicy': 'Retain'}}}


def _gate_copy():
    template = _template(f'{VERSION}-qualification')
    template['Resources']['Trail']['DeletionPolicy'] = 'Delete'
    template['Parameters']['QualificationFault'] = {'Type': 'String', 'Default': 'None'}
    return template


def _taking_the_watchdog_from(prefix):
    template = _template()
    template['Mappings']['Published']['Watchdog']['Url'] = f'{prefix}/watchdog.zip'
    return template


def _package(path, template, manifest=None):
    path.mkdir()
    body = template if isinstance(template, str) else json.dumps(template)
    (path / 'deploy.yaml').write_text(body, encoding='utf-8')
    digests = {'console.zip': 'c' * 64, 'watchdog.zip': 'd' * 64, 'deploy.yaml': hashlib.sha256(body.encode()).hexdigest()}
    (path / 'manifest.json').write_text(json.dumps({'version': VERSION, 'sha256': digests, **(manifest or {})}))
    return path


@pytest.fixture
def packages(tmp_path):
    """Verifies a customer package, published as YAML, against a gate copy and its manifest."""
    scripts = tmp_path / 'harness' / 'aws' / 'scripts'
    scripts.mkdir(parents=True)
    (scripts / 'qualification_package.py').write_text(PREPARE)
    (scripts / 'qualification-faults.py').write_text(FAULTS)

    def run(template, manifest=None, customer_template=None):
        customer = _package(tmp_path / 'customer', yaml.safe_dump(customer_template or _template()))
        copy = _package(tmp_path / 'copy', template, {'version': f'{VERSION}-qualification', **(manifest or {})})
        return subject.main(['--package', str(customer), '--qualification-package', str(copy),
                             '--harness', str(tmp_path / 'harness')])
    return run


def test_the_copy_the_installer_scripts_make_is_accepted(packages):
    assert packages(_gate_copy()) == 0


@pytest.mark.parametrize('change,named', [
    (lambda copy: copy['Resources']['Trail'].update(DeletionPolicy='Retain'), 'Resources.Trail'),
    (lambda copy: copy['Resources'].update(Extra={'Type': 'AWS::SNS::Topic'}), 'Resources.Extra'),
    (lambda copy: copy['Parameters']['Size'].update(Default=True), 'Parameters.Size'),
    (lambda copy: copy['Mappings']['Published']['Console'].update(Url=f'{HOST}/{VERSION}/console.zip'), 'Mappings.Published'),
    (lambda copy: copy.update(Description='another build'), 'Description'),
])
def test_any_other_difference_is_refused_by_name(packages, capsys, change, named):
    copy = _gate_copy()
    change(copy)
    assert packages(copy) == 1
    assert named in capsys.readouterr().err


@pytest.mark.parametrize('manifest,reason', [
    ({'version': '2026.1-rc.2-qualification'}, 'is version 2026.1-rc.2-qualification'),
    ({'sha256': {'console.zip': 'c' * 64, 'watchdog.zip': 'e' * 64, 'deploy.yaml': 'f' * 64}}, 'watchdog.zip differs'),
    ({'sha256': {'console.zip': 'c' * 64, 'deploy.yaml': 'f' * 64}}, 'watchdog.zip differs'),
])
def test_a_copy_from_another_publishing_run_is_refused(packages, capsys, manifest, reason):
    assert packages(_gate_copy(), manifest) == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize('customer_template,reason', [
    (_template('2026.1-rc.2'), f'is not bound to version {VERSION}'),
    (_taking_the_watchdog_from(f'{HOST}/2026.1-rc.2'), 'Watchdog.Url from another package'),
])
def test_a_customer_template_bound_to_another_package_is_refused(packages, capsys, customer_template, reason):
    assert packages(_gate_copy(), customer_template=customer_template) == 1
    assert reason in capsys.readouterr().err


@pytest.mark.parametrize('properties,named', [
    ({'PidMode': 'task'}, 'PidMode'), ({'EnableFaultInjection': True}, 'EnableFaultInjection'),
    ({'ContainerDefinitions': [{'Name': 'extra', 'Image': 'registry.example/amazon-ssm-agent:1'}]}, 'an agent container'),
])
def test_a_customer_template_that_lets_a_fault_reach_its_tasks_is_refused(packages, capsys, properties, named):
    task = {'Type': 'AWS::ECS::TaskDefinition', 'Properties': {'ContainerDefinitions': [], **properties}}
    customer, copy = _template(), _gate_copy()
    for template in (customer, copy):
        template['Resources']['ServerTask'] = task
    assert packages(copy, customer_template=customer) == 1
    assert f'what only a gate install may have: ServerTask: {named}' in capsys.readouterr().err


def test_an_installer_commit_without_the_scripts_is_refused(tmp_path, capsys):
    customer = _package(tmp_path / 'customer', _template())
    copy = _package(tmp_path / 'copy', _gate_copy(), {'version': f'{VERSION}-qualification'})
    assert subject.main(['--package', str(customer), '--qualification-package', str(copy),
                         '--harness', str(tmp_path / 'absent')]) == 1
    assert 'qualification_package.py' in capsys.readouterr().err


def test_the_only_file_that_may_differ_is_the_entry_template():
    ours, theirs = (json.dumps({'sha256': {'deploy.yaml': digest, 'waf.yaml': 'a'}}).encode() for digest in 'bc')
    pkg.require_same_files(ours, theirs)


def test_the_runs_itself_proof_takes_the_installer_at_the_lock_s_commit():
    workflow = yaml.safe_load((ROOT / '.github/workflows/produce-runs-itself-proof.yml').read_text())
    harness = next(step for step in workflow['jobs']['produce']['steps'] if (step.get('with') or {}).get('path') == 'harness')
    assert harness['with']['ref'] == '${{ inputs.harness_commit || steps.package.outputs.installer_sha }}'


def test_the_install_proof_verifies_the_copy_at_the_lock_s_installer_commit_before_it_has_credentials():
    workflow = yaml.safe_load((ROOT / '.github/workflows/produce-launch-stack-proof.yml').read_text())
    steps = workflow['jobs']['produce']['steps']
    verified = next(index for index, step in enumerate(steps) if 'verify_qualification_package.py' in str(step.get('run')))
    credentials = next(index for index, step in enumerate(steps) if 'configure-aws-credentials' in str(step.get('uses')))
    harness = next(index for index, step in enumerate(steps) if (step.get('with') or {}).get('path') == 'harness')
    assert harness < verified < credentials
    assert steps[harness]['with']['ref'] == '${{ inputs.harness_commit || steps.package.outputs.installer_sha }}'
    assert steps[verified]['if'] == "inputs.template_url == ''"


@pytest.mark.parametrize('kind', ['launch-stack', 'runs-itself'])
def test_each_proof_carries_the_lock_it_was_installed_from(kind):
    workflow = yaml.safe_load((ROOT / f'.github/workflows/produce-{kind}-proof.yml').read_text())
    steps = workflow['jobs']['produce']['steps']
    locked = next(step for step in steps if step.get('id') == 'package')
    assert 'round_receipts.py lock' in locked['run'] and '--out proof/platform-lock.json' in locked['run']
    upload = next(step for step in steps if (step.get('with') or {}).get('name') == f'{kind}-proof')
    assert 'proof/platform-lock.json' in upload['with']['path'].split()


@pytest.mark.parametrize('override', ['template_url', 'console_bundle_version'])
def test_an_install_that_overrides_the_candidate_leaves_no_proof(override):
    workflow = yaml.safe_load((ROOT / '.github/workflows/produce-launch-stack-proof.yml').read_text())
    steps = {step.get('name'): step for step in workflow['jobs']['produce']['steps']}
    for name in ('Verify emitted Launch Stack proof against receipt contract', 'Upload Launch Stack qualification proof'):
        assert f"inputs.{override} == ''" in steps[name]['if']
    assert '--installer-sha "$INSTALLER_SHA"' in steps['Deploy, observe, and tear down disposable Launch Stack']['run']
