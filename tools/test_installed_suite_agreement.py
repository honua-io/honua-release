"""The live sdk-contract receipt reads the rows the installed-client suite really writes."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

import image_row_receipt as rows
import kept_gate_receipt

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / 'certification/installed-clients'


def _load_suite():
    spec = importlib.util.spec_from_file_location('installed_client_suite', SUITE / 'run.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _passing_cells(suite, manifest, matrix):
    """The suite's own evaluation of every regression cell when each client's observation satisfies its oracle."""
    regression, judge = suite._regression(), suite._interop().judge
    scenarios, labels = regression.load_scenarios(), suite.client_labels(manifest['clientArtifacts'])
    evaluated = {}
    for cell in matrix['cells']:
        if cell['driver'] not in suite.SUITE_DRIVERS:
            continue
        scenario, artifact = scenarios[cell['scenario']], cell['artifact']
        interop = cell['driver'] == rows.INTEROP_DRIVER
        observed = {(scenario['id'], step['id']): {'api': step['api'] if interop else scenario['clients'][artifact][step['id']]}
                    for step in scenario['steps']}
        evaluated[cell['id']] = (
            judge.evaluate_cell(cell, scenario, observed, {}, {}, labels, str) if interop
            else regression.evaluate_cell(cell, scenario, artifact, observed, {}, {}, labels[artifact]))
    return evaluated


@pytest.fixture(scope='module')
def suite_receipt():
    manifest = yaml.safe_load((ROOT / 'platform-manifest.yaml').read_text(encoding='utf-8'))
    matrix = json.loads((SUITE / 'matrix.json').read_text(encoding='utf-8'))
    with pytest.MonkeyPatch.context() as patch:
        # Other certification suites have modules of the same names (oracles, judge); the suite must import its own.
        for folder in (SUITE / 'interop', SUITE):
            patch.syspath_prepend(str(folder))
            for sibling in folder.glob('*.py'):
                patch.delitem(sys.modules, sibling.stem, raising=False)
        suite = _load_suite()
        for module in (suite._regression(), suite._interop().judge):
            patch.setattr(module, 'judge_step', lambda *_: (True, 'matches the fixture'))
        patch.setattr(suite, 'run_suite', lambda pins, cells, _base: _passing_cells(suite, pins, cells))
        patch.setattr(suite, 'run_cell', lambda cell, *_: (cell['status'] == 'active', 'observed'))
        patch.setattr(suite, 'classify', lambda cell, *_: ('pass' if cell['status'] == 'active' else 'blocked', 'observed'))
        return manifest, suite.execute(manifest, matrix, 'https://example.invalid/run')


def test_every_sdk_operation_is_credited(suite_receipt):
    manifest, receipt = suite_receipt
    versions = {pin['package']: pin['version'] for pin in manifest['clientArtifacts'].values()}
    credited = {(package, operation) for package in rows.SDK_PACKAGES for operation in rows.SDK_OPERATIONS
                if rows._operation_passed(receipt, f'{package} {versions[package]}', operation)}
    wanted = {(package, operation) for package in rows.SDK_PACKAGES for operation in rows.SDK_OPERATIONS}
    assert wanted - credited == set()


def test_live_sdk_contract_receipt_passes_all_checks(suite_receipt, tmp_path):
    manifest, receipt = suite_receipt
    lock_path = tmp_path / 'platform-lock.json'
    kept_gate_receipt.ensure_lock(lock_path, ROOT / 'platform-manifest.yaml')
    lock_bytes = lock_path.read_bytes()
    lock = json.loads(lock_bytes)
    server_digest = manifest['components']['honua-server']['digest']
    schema_sha = lock['components']['geospatial-mcp']['artifacts'][0]['sha256']
    registries = rows.Registries(document_sha256=lambda _url: schema_sha)
    evidence = rows.Evidence(
        lock_bytes, manifest, {'live': {'status': 'pass'}, 'clients': receipt},
        {rows.INDEX: server_digest}, registries,
    )
    document = rows.build_receipt('gate-contract-live', evidence)
    assert document['status'] == 'pass'
    assert document['checks'] == {'total': 13, 'failed': 0}


def test_every_suite_driver_is_classified(suite_receipt):
    _, receipt = suite_receipt
    drivers = {cell['target'] for cell in receipt['results'] if cell.get('steps')}
    assert drivers == rows.SDK_DRIVERS | {rows.INTEROP_DRIVER, 'npm-cli', 'pypi-cli', 'npm-mcp-workflow'}


def test_every_command_line_sdk_operation_starts_with_the_program_name(suite_receipt):
    _, receipt = suite_receipt
    commands = [step['api'] for cell in receipt['results'] if cell['target'] in ('npm-cli', 'pypi-cli')
                for step in cell['steps'] if step['step'] in rows.SDK_OPERATIONS]
    assert commands and all(command.split()[0] == rows.COMMAND_LINE_CLIENT for command in commands)
