"""A chained AWS session lasts at most one hour, so a teardown that follows an install needs a session of its own."""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / '.github/workflows'
TEARDOWNS = [('produce-launch-stack-proof.yml', 'produce', '--cleanup-only'),
             ('produce-runs-itself-proof.yml', 'produce', 'runs_itself_install.py teardown'),
             ('candidate-round.yml', 'teardown', 'reap_gate_stacks.py --stack'),
             ('parameter-packages.yml', 'install', 'parameter_packages.py cleanup')]


def _assumes_the_lane_role(step):
    return (step.get('uses') == './.github/actions/gate-roles'
            or 'HONUA_GATE_LANE_ROLE_ARN' in str((step.get('with') or {}).get('role-to-assume')))


@pytest.mark.parametrize('workflow,job,command', TEARDOWNS)
def test_a_teardown_starts_with_a_session_of_its_own(workflow, job, command):
    steps = yaml.safe_load((WORKFLOWS / workflow).read_text())['jobs'][job]['steps']
    teardown = next(index for index, step in enumerate(steps) if command in str(step.get('run', '')))
    renewal = steps[teardown - 1]
    assert _assumes_the_lane_role(renewal), f"{workflow}: no step renews the roles right before {steps[teardown]['name']}"
    assert renewal.get('if') == steps[teardown].get('if')
