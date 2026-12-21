"""Every artifact one workflow run can upload, with its reusable workflows and composite actions expanded."""
from __future__ import annotations

from dataclasses import dataclass
import itertools
from pathlib import Path
import re

import yaml

import workflow_expressions as expressions

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
UPLOAD = 'actions/upload-artifact@'
DEFAULT_ARTIFACT = 'artifact'
# These differ between the jobs of one run, so equal text does not mean an equal name. Workflow `env` and
# `needs` outputs can be shared by several jobs, so they do not make a name job-local.
JOB_LOCAL = re.compile(r'\$\{\{.*\b(?:matrix|steps|job|runner|strategy)\.')


@dataclass(frozen=True)
class Upload:
    name: str
    job: str
    where: str


@dataclass(frozen=True)
class Place:
    """The workflow job a step belongs to, and the callers and steps that lead to it."""
    job: str
    path: str

    def step(self, position: int) -> 'Place':
        return Place(self.job, f'{self.path}#{position}')


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def triggers(workflow: dict) -> dict:
    found = workflow.get('on', workflow.get(True))
    return found if isinstance(found, dict) else {name: None for name in ([found] if isinstance(found, str) else found)}


def called_inputs(declared: dict | None, supplied: dict, values: dict) -> dict:
    """The callee's `inputs.*`: what the caller passes, else the declared default."""
    defaults = {'boolean': False, 'number': 0}
    resolved = {name: (spec or {}).get('default', defaults.get((spec or {}).get('type'), ''))
                for name, spec in (declared or {}).items()}
    resolved.update({name: expressions.render(value, values) for name, value in supplied.items()})
    return {f'inputs.{name}': value for name, value in resolved.items()}


def matrix_values(job: dict) -> list[dict]:
    """One set of `matrix.*` values per static matrix cell; a matrix built at run time stays unresolved."""
    matrix = (job.get('strategy') or {}).get('matrix')
    if not isinstance(matrix, dict):
        return [{}]
    axes = {name: cells for name, cells in matrix.items() if name not in ('include', 'exclude')}
    include, exclude = matrix.get('include') or [], matrix.get('exclude') or []
    if any(not isinstance(cells, list) for cells in [*axes.values(), include, exclude]):
        return [{}]
    cells = [dict(zip(axes, combination)) for combination in itertools.product(*axes.values())] if axes else []
    cells = [cell for cell in cells if not any(_matches(cell, rule) for rule in exclude)]
    for extra in include:
        cells = _with_include(cells, extra, set(axes))
    return [_flat('matrix', cell) for cell in cells] or [{}]


def _matches(cell: dict, rule: dict) -> bool:
    return all(cell.get(name) == value for name, value in rule.items())


def _with_include(cells: list[dict], extra: dict, axes: set[str]) -> list[dict]:
    """GitHub's `include`: extend every cell it fits without overwriting an axis value, else add a cell."""
    fits = [cell for cell in cells if all(cell.get(name, value) == value for name, value in extra.items() if name in axes)]
    if not fits:
        return [*cells, dict(extra)]
    return [{**cell, **extra} if cell in fits else cell for cell in cells]


def _flat(prefix: str, value: object) -> dict:
    if not isinstance(value, dict):
        return {prefix: value}
    return {name: leaf for key, child in value.items() for name, leaf in _flat(f'{prefix}.{key}', child).items()}


def _can_run(condition: object, values: dict) -> bool:
    value = expressions.evaluate(condition, values) if condition is not None else True
    return isinstance(value, expressions.Unresolved) or bool(value)


def _step_uploads(steps: list[dict], values: dict, place: Place) -> list[Upload]:
    found = []
    for position, step in enumerate(steps):
        uses = str(step.get('uses') or '')
        if not _can_run(step.get('if'), values):
            continue
        if uses.startswith(UPLOAD):
            name = expressions.render((step.get('with') or {}).get('name', DEFAULT_ARTIFACT), values)
            text = '${{' + name.expression + '}}' if isinstance(name, expressions.Unresolved) else str(name)
            found.append(Upload(text, place.job, place.step(position).path))
        elif uses.startswith('./'):
            action = load(ROOT / uses / 'action.yml')
            inputs = called_inputs(action.get('inputs'), step.get('with') or {}, values)
            found += _step_uploads(action['runs'].get('steps') or [], inputs, place.step(position))
    return found


def run_uploads(workflow: Path, inputs: dict | None = None, caller: str = '') -> list[Upload]:
    """The uploads of one run of `workflow`, called with `inputs` or started by an event when None."""
    found, values = [], inputs or {}
    for name, job in load(workflow)['jobs'].items():
        if not _can_run(job.get('if'), values):
            continue
        place = Place(f'{workflow.name}/{name}', f'{caller or workflow.name}/{name}')
        uses = str(job.get('uses') or '')
        for cell in matrix_values(job):
            cell_values = {**values, **cell}
            if uses.startswith('./'):
                callee = ROOT / uses
                declared = (triggers(load(callee))['workflow_call'] or {}).get('inputs')
                found += run_uploads(callee, called_inputs(declared, job.get('with') or {}, cell_values), place.path)
            else:
                found += _step_uploads(job.get('steps') or [], cell_values, place)
    return found


def collisions(uploads: list[Upload]) -> list[tuple[Upload, Upload]]:
    """Each pair of uploads in one run that share an artifact name."""
    return [(first, second) for first, second in itertools.combinations(uploads, 2)
            if first.name == second.name and not JOB_LOCAL.search(first.name)]
