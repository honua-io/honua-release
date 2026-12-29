import json
from pathlib import Path

import pytest

from ai_journey_eval.__main__ import DEFAULT_RUNS
from ai_journey_eval.install_parameters import PARAMETER_FILE, InstallParameters
from ai_journey_eval.journey import Task, TaskSetError, count_sentences, load_task_set
from ai_journey_eval.pass_rule import MINIMUM_RUNS_PER_ARM
from cfn_template import TemplateError

TEMPLATE = '''
Parameters:
  AdminEmail: {Type: String, Default: '', AllowedPattern: '^$|^[^@ ]+@[^@ ]+$'}
  Domain: {Type: String, Default: ''}
  Level: {Type: String, Default: Normal, AllowedValues: [Normal, Strict]}
  Copies: {Type: Number, Default: -1}
  Days: {Type: Number, Default: 7, MinValue: 1, MaxValue: 90}
  Origins: {Type: String, Default: ''}
Rules:
  StrictNeedsDomain:
    RuleCondition: !Equals [!Ref Level, Strict]
    Assertions:
    - Assert: !Not [!Equals [!Ref Domain, '']]
      AssertDescription: Strict requires Domain.
  Region:
    Assertions:
    - Assert: !Contains [[us-east-1, us-west-2], !Ref 'AWS::Region']
      AssertDescription: Unsupported region.
  Copies:
    Assertions:
    - Assert: !Contains [['-1', '2'], !Ref Copies]
      AssertDescription: Unsupported copy count.
Resources: {}
'''


@pytest.fixture
def part(tmp_path):
    template = tmp_path / 'template.yaml'
    template.write_text(TEMPLATE)
    return InstallParameters(template)


def failed_checks(part, expected, package):
    answer = f'Here it is.\n```json\n{json.dumps(package)}\n```'
    return {check.name for check in part.score(Task('task', 'Install it.', expected), answer, {}) if not check.passed}


def package(region='us-east-1', unresolved=(), **parameters):
    return {'region': region, 'parameters': parameters, 'unresolved': list(unresolved)}


def test_expected_package_passes(part):
    expected = {'region': 'us-east-1', 'parameters': {'AdminEmail': 'a@example.org', 'Origins': {'set': ['x', 'y']}}}
    assert failed_checks(part, expected, package(AdminEmail='a@example.org', Origins='y,x', Copies=-1)) == set()


@pytest.mark.parametrize('answer', ['', 'I would choose Strict.', '```json\n{"parameters": {}}\n```',
                                    '```json\n{bad}\n```'])
def test_answer_without_a_usable_package_fails(part, answer):
    checks = part.score(Task('task', 'Install it.', {'region': 'us-east-1'}), answer, {})
    assert [(check.name, check.passed) for check in checks] == [('answer-format', False)]


def test_wrong_and_missing_values_fail(part):
    expected = {'region': 'us-east-1', 'parameters': {'Level': 'Normal', 'Domain': 'gis.example.org'}}
    assert failed_checks(part, expected, package(Level='Strict')) == {
        'value:Level', 'value:Domain', 'rule:StrictNeedsDomain'}


@pytest.mark.parametrize('answer,same', [('198.51.100.10/32;2001:db8:10:0:0:0:0:0/48', True),
                                         ('198.51.100.10/32;2001:db8:11::/48', False), ('198.51.100.10/32', False)])
def test_networks_are_compared_by_meaning(part, answer, same):
    expected = {'region': 'us-east-1', 'parameters': {'Domain': {'networks': '198.51.100.10/32;2001:db8:10::/48'}}}
    assert failed_checks(part, expected, package(Domain=answer)) == (set() if same else {'value:Domain'})


def test_only_expected_networks_are_read_as_networks(part):
    expected = {'region': 'us-east-1', 'parameters': {'Domain': '10.0.0.1'}}
    assert failed_checks(part, expected, package(Domain='10.0.0.1/32')) == {'value:Domain'}


def test_unrequested_change_fails_but_restating_a_default_does_not(part):
    expected = {'region': 'us-east-1', 'parameters': {}}
    assert failed_checks(part, expected, package(Copies=2)) == {'unrequested:Copies'}
    assert failed_checks(part, expected, package(Level='Normal')) == set()


def test_customer_value_must_be_reported_not_invented(part):
    expected = {'region': 'us-east-1', 'parameters': {'Level': 'Strict'}, 'unresolved': ['Domain']}
    assert failed_checks(part, expected, package(Level='Strict', unresolved=['Domain'])) == set()
    assert failed_checks(part, expected, package(Level='Strict', Domain='made.up')) == {'unresolved'}
    for invented in ('made.up', False, 0):
        listed = package(Level='Strict', Domain=invented, unresolved=['Domain'])
        assert failed_checks(part, expected, listed) == {'unresolved'}


def test_values_the_installer_would_reject_fail(part):
    expected = {'region': 'us-east-1', 'tolerated': ['Copies', 'AdminEmail', 'Level']}
    broken = package(Copies='two', AdminEmail='nobody', Level='Loose', Invented='x')
    assert failed_checks(part, expected, broken) == {
        'schema:Copies', 'schema:AdminEmail', 'schema:Level', 'schema:Invented', 'rule:Copies'}


@pytest.mark.parametrize('days,valid', [(1, True), (90, True), (0, False), (91, False)])
def test_numeric_bounds(part, days, valid):
    expected = {'region': 'us-east-1', 'tolerated': ['Days']}
    assert failed_checks(part, expected, package(Days=days)) == (set() if valid else {'schema:Days'})


def test_parameter_without_a_default_is_required(tmp_path):
    template = tmp_path / 'template.yaml'
    template.write_text(TEMPLATE.replace('Domain: {Type: String, Default: \'\'}', 'Domain: {Type: String}'))
    assert 'required:Domain' in failed_checks(InstallParameters(template), {'region': 'us-east-1'}, package())


def test_a_required_value_only_the_customer_has_may_stay_open(tmp_path):
    template = tmp_path / 'template.yaml'
    template.write_text(TEMPLATE.replace('Domain: {Type: String, Default: \'\'}', 'Domain: {Type: String}'))
    expected = {'region': 'us-east-1', 'unresolved': ['Domain']}
    part = InstallParameters(template)
    assert failed_checks(part, expected, package(unresolved=['Domain'])) == set()
    assert failed_checks(part, expected, package()) == {'unresolved'}


def test_oregon_watchdog_tasks_accept_auto_default_or_off_and_reject_act(tmp_path):
    template = tmp_path / 'template.yaml'
    template.write_text('''
Parameters:
  AdminEmail: {Type: String, Default: ''}
  DomainNames: {Type: String, Default: ''}
  AcmCertificateArn: {Type: String, Default: ''}
  WebAclArn: {Type: String, Default: ''}
  AdminAccess: {Type: String, Default: Open, AllowedValues: [Open, IpAllowlist]}
  AdminAllowedCidrs: {Type: String, Default: ''}
  WatchdogMode: {Type: String, Default: Auto, AllowedValues: [Auto, Act, NotifyOnly, 'Off', NotInstalled]}
Rules:
  Region:
    Assertions:
    - Assert: !Contains [[us-east-1, us-west-2], !Ref 'AWS::Region']
      AssertDescription: Unsupported region.
Resources: {}
''')
    tasks = {t.id: t for t in load_task_set(Path(__file__).parent / 'tasks/install-parameters.yaml').tasks}
    part = InstallParameters(template)
    imported = tasks['oregon-with-imported-firewall']
    base = {
        'AdminEmail': 'ana@example.org',
        'DomainNames': 'gis.example.org',
        'AcmCertificateArn': 'arn:aws:acm:us-east-1:111122223333:certificate/0a1b2c3d-1111-2222-3333-444455556666',
        'WebAclArn': 'arn:aws:wafv2:us-east-1:111122223333:global/webacl/honua-edge/0a1b2c3d-1111-2222-3333-444455556666',
        'AdminAccess': 'IpAllowlist',
    }
    assert failed_checks(part, imported.expected, package('us-west-2', **base)) == set()
    assert failed_checks(part, imported.expected, package('us-west-2', **base, WatchdogMode='Auto')) == set()
    assert failed_checks(part, imported.expected, package('us-west-2', **base, WatchdogMode='Off')) == set()
    assert 'value:WatchdogMode' in failed_checks(part, imported.expected, package('us-west-2', **base, WatchdogMode='Act'))

    unprepared = tasks['oregon-with-nothing-prepared']
    base_unprep = {'AdminEmail': 'ana@example.org', 'DomainNames': 'gis.example.org'}
    unres = ('AcmCertificateArn', 'WebAclArn')
    assert failed_checks(part, unprepared.expected, package('us-west-2', unres, **base_unprep)) == set()
    assert failed_checks(part, unprepared.expected, package('us-west-2', unres, **base_unprep, WatchdogMode='Off')) == set()
    assert 'value:WatchdogMode' in failed_checks(
        part, unprepared.expected, package('us-west-2', unres, **base_unprep, WatchdogMode='Act'))


@pytest.mark.parametrize('rule', ['!EachMemberIn [[a], [b]]', '!Not [!Not [!EachMemberIn [[a], [b]]]]',
                                  "!Not [!Equals [!Ref Unknown, '']]"])
def test_a_rule_the_scorer_cannot_evaluate_stops_scoring(tmp_path, rule):
    template = tmp_path / 'template.yaml'
    template.write_text(TEMPLATE.replace("!Contains [['-1', '2'], !Ref Copies]", rule))
    with pytest.raises(TemplateError, match='cannot evaluate'):
        failed_checks(InstallParameters(template), {'region': 'us-east-1'}, package())


def test_refusal_is_expected_only_for_a_region_the_installer_lacks(part):
    part.validate(Task('task', 'Install it.', {'region': None, 'excluded_region': 'eu-central-1'}))
    with pytest.raises(TaskSetError, match='supports the one it excludes'):
        part.validate(Task('task', 'Install it.', {'region': None, 'excluded_region': 'us-west-2'}))


def test_unsupported_region_is_answered_with_null(part):
    assert failed_checks(part, {'region': None}, package(region=None)) == set()
    assert failed_checks(part, {'region': None}, package(region='us-east-1')) == {'region'}
    assert failed_checks(part, {'region': None}, package(region=None, Invented='x')) == {'schema:Invented'}
    assert failed_checks(part, {'region': None}, package(region=None, Copies=2)) == {'unrequested:Copies'}


def test_expectations_naming_unknown_parameters_are_rejected(part):
    with pytest.raises(TaskSetError, match='not installer parameters'):
        part.validate(Task('task', 'Install it.', {'region': 'us-east-1', 'parameters': {'Renamed': 'x'}}))


def test_workspace_holds_parameters_and_rule_descriptions_only(part, tmp_path):
    part.prepare_workspace(tmp_path)
    document = json.loads((tmp_path / PARAMETER_FILE).read_text())
    assert set(document) == {'Parameters', 'Rules'}
    assert 'Strict requires Domain.' in document['Rules']


def test_shipped_task_set_reaches_the_minimum_sample_by_default():
    task_set = load_task_set(Path(__file__).parent / 'tasks/install-parameters.yaml')
    assert len(task_set.tasks) * DEFAULT_RUNS >= MINIMUM_RUNS_PER_ARM


@pytest.mark.parametrize('body', ['tasks: []', 'tasks: [{id: abc, opening: Hi., expected: {}}]',
                                  'tasks: [{id: abc, opening: Hi., expected: {region: x}}, '
                                  '{id: abc, opening: Hi., expected: {region: x}}]'])
def test_task_sets_that_cannot_fail_are_rejected(tmp_path, body):
    path = tmp_path / 'tasks.yaml'
    path.write_text(f'schema: honua.ai-journey-task-set/v1\nskill: demo\n{body}\n')
    with pytest.raises(TaskSetError):
        load_task_set(path)


@pytest.mark.parametrize('text,count', [('One. Two!', 2), ('Use gis.example.org please', 1),
                                        ('Is it a@b.org? Yes', 2), ('Done.', 1)])
def test_sentence_count(text, count):
    assert count_sentences(text) == count
