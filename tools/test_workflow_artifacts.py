"""No two jobs of one workflow run upload the same artifact name: the second upload is refused."""
from pathlib import Path

import pytest

import workflow_artifacts as artifacts
import workflow_expressions as expressions

# Jobs whose conditions exclude each other, so one run never reaches both uploads.
EXCLUSIVE = frozenset({
    frozenset({'agent-ops.yml/pilot-stub', 'agent-ops.yml/stub'}),
    frozenset({'agent-ops.yml/pilot-stub', 'agent-ops.yml/live'}),
    frozenset({'agent-ops.yml/stub', 'agent-ops.yml/live'}),
    frozenset({'gate-dr.yml/receipt', 'gate-dr.yml/cfn-receipt'}),
    frozenset({'live-round.yml/round', 'live-round.yml/gate_round'}),
})


def started_by_an_event() -> list[Path]:
    return [path for path in sorted(artifacts.WORKFLOWS.glob('*.yml'))
            if set(artifacts.triggers(artifacts.load(path))) != {'workflow_call'}]


@pytest.mark.parametrize('workflow', started_by_an_event(), ids=lambda path: path.name)
def test_one_run_never_uploads_an_artifact_name_twice(workflow):
    problems = [f'{first.name}: {first.where} and {second.where}'
                for first, second in artifacts.collisions(artifacts.run_uploads(workflow))
                if frozenset({first.job, second.job}) not in EXCLUSIVE]
    assert problems == []


def test_every_exclusive_pair_still_shares_a_name():
    shared = {frozenset({first.job, second.job}) for path in started_by_an_event()
              for first, second in artifacts.collisions(artifacts.run_uploads(path))}
    assert shared == EXCLUSIVE


def test_the_train_keeps_both_live_gates_receipts():
    names = {upload.job: upload.name for upload in artifacts.run_uploads(artifacts.WORKFLOWS / 'release-train.yml')
             if upload.name.endswith('promise-receipts')}
    assert names == {'gate-launch-stack.yml/launch-stack': 'launch-stack-promise-receipts',
                     'gate-runs-itself.yml/runs-itself': 'runs-itself-promise-receipts'}


@pytest.mark.parametrize('gate', ['gate-launch-stack.yml', 'gate-runs-itself.yml'])
def test_a_dispatched_live_gate_uploads_the_contract_artifact(gate):
    names = [upload.name for upload in artifacts.run_uploads(artifacts.WORKFLOWS / gate, {'inputs.receipt_artifact': ''})]
    assert names == ['release-promise-receipts']


def test_a_collision_between_two_called_gates_is_found(tmp_path, monkeypatch):
    workflows = tmp_path / '.github/workflows'
    workflows.mkdir(parents=True)
    upload = 'steps: [{uses: actions/upload-artifact@v7, if: inputs.emit, with: {name: receipts}}]'
    for gate in ('one', 'two'):
        (workflows / f'{gate}.yml').write_text(
            f'on: {{workflow_call: {{inputs: {{emit: {{type: boolean}}}}}}}}\njobs: {{verify: {{{upload}}}}}\n')
    train = workflows / 'train.yml'
    monkeypatch.setattr(artifacts, 'ROOT', tmp_path)
    for emit, expected in (('true', 1), ('false', 0)):
        train.write_text('on: push\njobs:\n' + ''.join(
            f'  {gate}: {{uses: ./.github/workflows/{gate}.yml, with: {{emit: {emit}}}}}\n' for gate in ('one', 'two')))
        assert len(artifacts.collisions(artifacts.run_uploads(train))) == expected


def test_a_matrix_calling_a_reusable_workflow_is_expanded_per_cell(tmp_path, monkeypatch):
    workflows = tmp_path / '.github/workflows'
    workflows.mkdir(parents=True)
    (workflows / 'gate.yml').write_text(
        'on: {workflow_call: {inputs: {suffix: {type: string}}}}\n'
        'jobs: {verify: {steps: [{uses: actions/upload-artifact@v7, with: {name: receipts}}]}}\n')
    train = workflows / 'train.yml'
    train.write_text('on: push\njobs:\n  gate:\n    strategy: {matrix: {arch: [x64, arm64]}}\n'
                     '    uses: ./.github/workflows/gate.yml\n    with: {suffix: "${{ matrix.arch }}"}\n')
    monkeypatch.setattr(artifacts, 'ROOT', tmp_path)
    assert len(artifacts.collisions(artifacts.run_uploads(train))) == 1


def test_a_name_built_from_shared_env_or_needs_is_still_compared():
    shared = [artifacts.Upload('${{ env.RECEIPTS }}', 'w/a', 'w/a#0'), artifacts.Upload('${{ env.RECEIPTS }}', 'w/b', 'w/b#0'),
              artifacts.Upload('${{ needs.plan.outputs.n }}', 'w/a', 'w/a#1'),
              artifacts.Upload('${{ needs.plan.outputs.n }}', 'w/b', 'w/b#1')]
    assert len(artifacts.collisions(shared)) == 2


def test_matrix_cells_follow_include_and_exclude():
    job = {'strategy': {'matrix': {'os': ['linux', 'windows'], 'arch': ['x64', 'arm64'],
                                   'exclude': [{'os': 'windows', 'arch': 'arm64'}],
                                   'include': [{'os': 'linux', 'label': 'l'}, {'os': 'mac', 'arch': 'arm64'}]}}}
    assert artifacts.matrix_values(job) == [
        {'matrix.os': 'linux', 'matrix.arch': 'x64', 'matrix.label': 'l'},
        {'matrix.os': 'linux', 'matrix.arch': 'arm64', 'matrix.label': 'l'},
        {'matrix.os': 'windows', 'matrix.arch': 'x64'},
        {'matrix.os': 'mac', 'matrix.arch': 'arm64'},
    ]


@pytest.mark.parametrize('expression, value', [
    ("inputs.name || 'fallback'", 'fallback'), ("inputs.on && 'yes' || 'no'", 'yes'), ("!inputs.on", False),
    ("inputs.on == true", True), ("inputs.name != ''", False), ("needs.x.result && false", False),
    ("format('{0}-{1}', 'a', 'b')", 'a-b'), ("(inputs.on || false) && 'x'", 'x'),
])
def test_known_expressions_have_their_value(expression, value):
    assert expressions.evaluate(expression, {'inputs.name': '', 'inputs.on': True}) == value


@pytest.mark.parametrize('expression', ['needs.x.result', 'always()', "github.ref == 'x'", 'fromJSON(needs.x).y[0]'])
def test_run_time_expressions_stay_unresolved(expression):
    assert isinstance(expressions.evaluate(expression, {}), expressions.Unresolved)
