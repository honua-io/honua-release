"""Only GitHub's step record can say that a run never began its work."""
from __future__ import annotations

import pytest
import yaml

import release_promise_v2 as promise
from run_history import INPUT_CHECKS, never_began

INPUT_CHECK = 'Use the immutable candidate inputs'
RUN = {'html_url': 'run-1', 'conclusion': 'cancelled', 'actor': {'login': 'first'}, 'triggering_actor': {'login': 'second'}}
WAITED = {'name': 'verify', 'conclusion': 'cancelled', 'steps': []}


def job(*steps: tuple[str, str], conclusion: str = 'failure', name: str = 'verify') -> dict:
    return {'name': name, 'conclusion': conclusion, 'steps': [{'name': step, 'conclusion': end} for step, end in steps]}


REFUSED = job(('Set up job', 'success'), (INPUT_CHECK, 'failure'), ('Run the suite', 'skipped'), ('Upload', 'success'))
WORKED = job(('Set up job', 'success'), (INPUT_CHECK, 'success'), ('Run the suite', 'failure'))


@pytest.mark.parametrize(('jobs', 'reason'), [
    ([], 'cancelled before any step ran'), ([WAITED, WAITED | {'conclusion': 'skipped'}], 'cancelled before any step ran'),
    ([REFUSED, WAITED | {'conclusion': 'skipped'}], 'its inputs were refused')])
def test_a_run_that_waited_in_vain_or_was_refused_never_began(jobs, reason):
    assert never_began(RUN, jobs) == {'run': 'run-1', 'actor': 'second', 'reason': reason}


@pytest.mark.parametrize('jobs', [
    [WORKED], [REFUSED, WORKED], [WAITED, WORKED], [WAITED | {'conclusion': 'failure'}], [{'name': 'verify', 'conclusion': 'cancelled'}],
    [job(('Set up job', 'cancelled'), conclusion='cancelled')], [job(('Install', 'failure'), (INPUT_CHECK, 'skipped'))]],
    ids=['it worked', 'one job worked', 'one job waited', 'GitHub failed it', 'steps unknown', 'cancelled in a step',
         'something else failed'])
def test_any_other_run_may_have_begun(jobs):
    assert never_began(RUN, jobs) is None


def test_a_successful_run_began():
    assert never_began(RUN | {'conclusion': 'success'}, []) is None


def test_a_job_that_only_reports_is_no_work():
    report = job(('Judge', 'failure'), name='verdict')
    assert never_began(RUN, [REFUSED, report], ('verdict',)) and never_began(RUN, [REFUSED, report]) is None


def test_every_producer_here_checks_its_inputs_before_it_works():
    workflows = promise.ROOT / '.github' / 'workflows'
    built = [row['producer'] for row in promise.load_contract()['rows'] if row['producer']['state'] == 'built']
    names = {name for producer in built if producer.get('repo') == 'honua-io/honua-release' for name in producer['workflows']}
    for name in {*names, 'release-gates.yml'}:
        jobs = yaml.safe_load((workflows / name).read_text(encoding='utf-8'))['jobs']
        assert INPUT_CHECKS & {step.get('name') for job in jobs.values() for step in job.get('steps', [])}, name
