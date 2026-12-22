import json
from pathlib import Path

import pytest

from ai_journey_eval.install_parameters import PARAMETER_FILE, InstallParameters
from ai_journey_eval.journey import Task, TaskSetError, count_sentences, load_task_set

TEMPLATE = '''
Parameters:
  AdminEmail: {Type: String, Default: '', AllowedPattern: '^$|^[^@ ]+@[^@ ]+$'}
  Domain: {Type: String, Default: ''}
  Level: {Type: String, Default: Normal, AllowedValues: [Normal, Strict]}
  Copies: {Type: Number, Default: -1}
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
    return {check.name for check in part.score(Task('task', 'Install it.', expected), answer) if not check.passed}


def package(region='us-east-1', unresolved=(), **parameters):
    return {'region': region, 'parameters': parameters, 'unresolved': list(unresolved)}


def test_expected_package_passes(part):
    expected = {'region': 'us-east-1', 'parameters': {'AdminEmail': 'a@example.org', 'Origins': {'set': ['x', 'y']}}}
    assert failed_checks(part, expected, package(AdminEmail='a@example.org', Origins='y,x', Copies=-1)) == set()


@pytest.mark.parametrize('answer', ['', 'I would choose Strict.', '```json\n{"parameters": {}}\n```',
                                    '```json\n{bad}\n```'])
def test_answer_without_a_usable_package_fails(part, answer):
    checks = part.score(Task('task', 'Install it.', {'region': 'us-east-1'}), answer)
    assert [(check.name, check.passed) for check in checks] == [('answer-format', False)]


def test_wrong_and_missing_values_fail(part):
    expected = {'region': 'us-east-1', 'parameters': {'Level': 'Normal', 'Domain': 'gis.example.org'}}
    assert failed_checks(part, expected, package(Level='Strict')) == {
        'value:Level', 'value:Domain', 'rule:StrictNeedsDomain'}


def test_unrequested_change_fails_but_restating_a_default_does_not(part):
    expected = {'region': 'us-east-1', 'parameters': {}}
    assert failed_checks(part, expected, package(Copies=2)) == {'unrequested:Copies'}
    assert failed_checks(part, expected, package(Level='Normal')) == set()


def test_customer_value_must_be_reported_not_invented(part):
    expected = {'region': 'us-east-1', 'parameters': {'Level': 'Strict'}, 'unresolved': ['Domain']}
    assert failed_checks(part, expected, package(Level='Strict', unresolved=['Domain'])) == set()
    assert failed_checks(part, expected, package(Level='Strict', Domain='made.up')) == {'unresolved'}


def test_values_the_installer_would_reject_fail(part):
    expected = {'region': 'us-east-1', 'tolerated': ['Copies', 'AdminEmail', 'Level']}
    broken = package(Copies='two', AdminEmail='nobody', Level='Loose', Invented='x')
    assert failed_checks(part, expected, broken) == {
        'schema:Copies', 'schema:AdminEmail', 'schema:Level', 'schema:Invented', 'rule:Copies'}


def test_unsupported_region_is_answered_with_null(part):
    assert failed_checks(part, {'region': None}, package(region=None)) == set()
    assert failed_checks(part, {'region': None}, package(region='us-east-1')) == {'region'}


def test_expectations_naming_unknown_parameters_are_rejected(part):
    with pytest.raises(TaskSetError, match='not installer parameters'):
        part.validate(Task('task', 'Install it.', {'region': 'us-east-1', 'parameters': {'Renamed': 'x'}}))


def test_workspace_holds_parameters_and_rule_descriptions_only(part, tmp_path):
    part.prepare_workspace(tmp_path)
    document = json.loads((tmp_path / PARAMETER_FILE).read_text())
    assert set(document) == {'Parameters', 'Rules'}
    assert 'Strict requires Domain.' in document['Rules']


def test_shipped_task_set_is_well_formed():
    task_set = load_task_set(Path(__file__).parent / 'tasks/install-parameters.yaml')
    assert len(task_set.tasks) >= 12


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
