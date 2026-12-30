"""Workflows that test the server for a case that nobody has built yet.

While the case is missing, its gate is not proven. Admission and promotion do not read the gate plan, so each entry also blocks
them. Once the case is built, the entry is invalid, and the workflow has to move to `alsoTestedBy` or `notTesters` in the
change that builds the case."""
from __future__ import annotations

FIELD = 'testersOfPlannedCases'
ENTRY_FIELDS = frozenset({'repo', 'workflow', 'case'})


def shape_problems(listed: object) -> list[str]:
    if isinstance(listed, list) and all(isinstance(item, dict) and set(item) == ENTRY_FIELDS
                                        and all(isinstance(text, str) and text for text in item.values()) for item in listed):
        return []
    return [f'release promise {FIELD} must list a repo, a workflow and the planned case that will answer for it']


def _is_planned(case: dict, plan: dict) -> bool:
    return 'missing' in case or plan['producers'][case['producer']]['state'] == 'planned'


def case_problems(contract: dict, plan: dict) -> list[str]:
    """The entries whose case is unknown or already built."""
    cases = {case['id']: _is_planned(case, plan) for gate in plan['gates'] for case in gate['cases']}
    problems = {True: None, False: 'is built, so list the workflow in alsoTestedBy or notTesters',
                None: 'is not in the gate plan'}
    return [f'{item["repo"]} {item["workflow"]}: the case {item["case"]} {problem}'
            for item in contract[FIELD] if (problem := problems[cases.get(item['case'])])]


def blocking_limits(contract: dict) -> tuple[str, ...]:
    """Nobody reads the failures of these workflows, so nothing is admitted or promoted while one is left."""
    waiting = sorted({item['workflow'] for item in contract[FIELD]})
    return (f'the failures of {len(waiting)} workflows are not read until their cases of the gate plan are built: {", ".join(waiting)}',) if waiting else ()


def named_twice(contract: dict) -> list[str]:
    """The workflows that are said to test the server and not to test it, or to have a case and still wait for one."""
    also = {(item['repo'], item['workflow']) for row in contract['rows']
            for listed in row['producer'].get('alsoTestedBy', {}).values() for item in listed}
    lists = [also, *({(item['repo'], item['workflow']) for item in contract[name]} for name in ('notTesters', FIELD))]
    once: set = set()
    twice: set = set()
    for named in lists:
        twice |= once & named
        once |= named
    return [f'{repo} {workflow} is in more than one of alsoTestedBy, notTesters and {FIELD}' for repo, workflow in sorted(twice)]
