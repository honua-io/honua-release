"""No agent e2e workflow offers or targets a Redis topology."""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / '.github/workflows').glob('*agent-e2e*.yml'))
REDIS_TOPOLOGY = re.compile(r'redis[-_ ](?:on|off|mode|enabled)\b|--redis\b', re.IGNORECASE)


def dispatch_inputs(path):
    triggers = yaml.safe_load(path.read_text())[True]
    if not isinstance(triggers, dict):
        return {}
    inputs = {}
    for event in ('workflow_dispatch', 'workflow_call'):
        inputs |= (triggers.get(event) or {}).get('inputs') or {}
    return inputs


@pytest.mark.parametrize('path', WORKFLOWS, ids=lambda path: path.name)
def test_workflow_has_no_redis_input(path):
    assert not [name for name in dispatch_inputs(path) if 'redis' in name.lower()]


@pytest.mark.parametrize('path', WORKFLOWS, ids=lambda path: path.name)
def test_workflow_names_no_redis_topology(path):
    assert not REDIS_TOPOLOGY.findall(path.read_text())

