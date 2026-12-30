"""Which attempts count for a server image, and which one of them may be repeated."""
from __future__ import annotations

import pytest

import yaml

import attempt_rule
from attempt_rule import (
    INPUT_CHECKS, OTHER, SAME, UNKNOWN, Attempt, Server, compared, counts_against, digests_in, every_run, gaps, never_began, not_counted, outcome, read_attempts,
    refused_call_fault, unstarted_fault)
import release_promise_v2 as promise

FAULT = 'AWS refused DescribeAlarms with AccessDenied at 2026-12-29T10:00:00Z'
LOST = Attempt('run-1', 'no answer', FAULT)
PASSED = Attempt('run-2')
CALL = {'called': 'DescribeAlarms', 'code': 'AccessDenied', 'at': '2026-12-29T10:00:00Z',
        'refusal': 'AWS refused the alarms', 'error': 'An error occurred (AccessDenied)'}
NEVER_STARTED = {'name': 'verify', 'conclusion': 'failure', 'steps': []}


def test_attempts_that_all_passed_have_nothing_to_show():
    assert outcome([PASSED, PASSED]) == outcome([PASSED])
    assert outcome([PASSED]).problem is None and outcome([PASSED]).retry is None


def test_a_proven_fault_is_retried_once_and_shown():
    judged = outcome([LOST, PASSED])
    assert judged.problem is None
    assert judged.retry == {'failedRun': 'run-1', 'problem': 'no answer', 'fault': FAULT, 'retryRun': 'run-2'}


@pytest.mark.parametrize('attempts', [
    [Attempt('run-1', 'lost a write'), PASSED], [LOST], [LOST, LOST, PASSED], [PASSED, LOST],
    [LOST, Attempt('run-2', 'lost a write')], [Attempt('run-1', 'lost a write'), LOST, PASSED]],
    ids=['no proven fault', 'not retried', 'a retry of a retry', 'not retried after a pass', 'a retry that failed',
         'a product failure beside a fault'])
def test_every_other_failure_stays(attempts):
    judged = outcome(attempts)
    assert judged.problem and judged.retry is None


@pytest.mark.parametrize('problems', [['AWS refused the alarms'], ['AWS refused the alarms; An error occurred (AccessDenied)']])
def test_a_refused_call_that_explains_every_problem_is_a_fault(problems):
    assert refused_call_fault(problems, [CALL]) == FAULT


@pytest.mark.parametrize(('problems', 'calls'), [
    (['AWS refused the alarms', 'recovery took 700 s'], [CALL]), (['AWS refused the alarms after 700 s'], [CALL]),
    ([], [CALL]), ([''], [CALL]), ([None], [CALL]), (['AWS refused the alarms'], []), (['AWS refused the alarms'], None),
    (['AWS refused the alarms'], [CALL | {'code': 'Throttling'}]),
    (['AWS refused the alarms', '3 acknowledged writes were lost'], [CALL]),
    (['AWS refused the alarms'], [{'refusal': 'AWS refused the alarms'}]), (['AWS refused the alarms'], ['a person said so'])])
def test_a_problem_no_refused_call_explains_is_not_a_fault(problems, calls):
    assert refused_call_fault(problems, calls) is None


RUN_URL = 'https://api/runs/7'
INPUT_CHECK = 'Use the immutable candidate inputs'
WAITED = {'name': 'verify', 'conclusion': 'cancelled', 'steps': []}


def job(*steps: tuple[str, str], conclusion: str = 'failure', name: str = 'verify') -> dict:
    return {'name': name, 'conclusion': conclusion, 'steps': [{'name': step, 'conclusion': end} for step, end in steps]}


REFUSED = job(('Set up job', 'success'), (INPUT_CHECK, 'failure'), ('Run the suite', 'skipped'), ('Upload', 'success'))
WORKED = job(('Set up job', 'success'), (INPUT_CHECK, 'success'), ('Run the suite', 'failure'))
SCANNED = job(('Scan the image', 'success'), conclusion='success', name='image-scan')


def test_an_attempt_in_which_github_ran_nothing_is_a_fault():
    skipped = {'name': 'report', 'conclusion': 'skipped', 'steps': []}
    assert unstarted_fault([NEVER_STARTED, skipped]) == 'GitHub ran no step of any job and failed verify'


@pytest.mark.parametrize('jobs', [
    [], [NEVER_STARTED | {'conclusion': 'cancelled'}], [{'name': 'verify', 'conclusion': 'failure'}], [WORKED],
    [SCANNED, NEVER_STARTED | {'name': 'report'}], [NEVER_STARTED, WORKED]],
    ids=['no job', 'no failure', 'steps unknown', 'a step ran', 'only the reporting job never started', 'another job failed'])
def test_an_attempt_in_which_anything_ran_is_not_a_fault(jobs):
    assert unstarted_fault(jobs) is None


@pytest.mark.parametrize(('jobs', 'reason'), [
    ([], 'cancelled before any step ran'), ([WAITED, WAITED | {'conclusion': 'skipped'}], 'cancelled before any step ran'),
    ([REFUSED, WAITED | {'conclusion': 'skipped'}], 'its inputs were refused')])
def test_an_attempt_that_waited_in_vain_or_was_refused_never_began(jobs, reason):
    assert never_began('cancelled', jobs) == reason


@pytest.mark.parametrize('jobs', [
    [WORKED], [REFUSED, WORKED], [WAITED, WORKED], [NEVER_STARTED], [{'name': 'verify', 'conclusion': 'cancelled'}],
    [job(('Set up job', 'cancelled'), conclusion='cancelled')], [job(('Install', 'failure'), (INPUT_CHECK, 'skipped'))]],
    ids=['it worked', 'one job worked', 'one job waited', 'GitHub failed it', 'steps unknown', 'cancelled in a step',
         'something else failed'])
def test_any_other_attempt_may_have_begun(jobs):
    assert never_began('cancelled', jobs) is None


def test_a_successful_attempt_began():
    assert never_began('success', []) is None


def test_every_attempt_of_a_run_is_read_with_who_started_it():
    run = {'html_url': 'run-7', 'run_attempt': 2, 'conclusion': 'success', 'status': 'completed',
           'triggering_actor': {'login': 'second'}}
    answers = {f'{RUN_URL}/attempts/1': {'html_url': 'run-7/attempts/1', 'conclusion': 'cancelled', 'actor': {'login': 'first'}},
               f'{RUN_URL}/attempts/1/jobs?per_page=100&page=1': {'jobs': [], 'total_count': 0},
               f'{RUN_URL}/attempts/2/jobs?per_page=100&page=1': {'jobs': [SCANNED], 'total_count': 2},
               f'{RUN_URL}/attempts/2/jobs?per_page=100&page=2': {'jobs': [job(('Judge', 'failure'), name='verdict')], 'total_count': 2}}
    first, second = read_attempts(run, RUN_URL, answers.__getitem__, lambda name: name != 'verdict')
    assert not_counted([first, second]) == [{'run': 'run-7/attempts/1', 'actor': 'first', 'reason': 'cancelled before any step ran'}]
    assert (second['actor'], second['started'], second['unsuccessful']) == ('second', ['image-scan'], [])


def test_a_run_that_has_not_finished_may_still_begin():
    run = {'html_url': 'run-7', 'run_attempt': 1, 'conclusion': None, 'status': 'queued'}
    [attempt] = read_attempts(run, RUN_URL, lambda url: {'jobs': [], 'total_count': 0})
    assert attempt['neverBegan'] is None


def test_jobs_that_github_does_not_list_in_full_are_no_answer():
    with pytest.raises(ValueError):
        read_attempts({'html_url': 'run-7', 'run_attempt': 1}, RUN_URL, lambda url: {'jobs': [], 'total_count': 1})


@pytest.mark.parametrize(('numbers', 'since', 'asking', 'missing'), [
    ([1, 2, 3], 2, 0, None), ([1, 3], 2, 0, '2'), ([1, 3, 4], 4, 0, None), ([1, 2], 1, 4, '3'), ([2, 5], 5, 0, '3, 4'),
    ([3, 5], 0, 0, '1, 2, 4'), ([1, 3, 5], 2, 0, '2, 4'), ([], 1, 1, None)],
    ids=['none', 'just after the last older run', 'before the last older run', 'before the run that asks', 'several',
         'a server without a date', 'between runs of any server', 'the first run asks before it is listed'])
def test_a_deleted_run_leaves_a_gap(numbers, since, asking, missing):
    listed = [{'run_number': number, 'created_at': f'2026-12-0{number}'} for number in numbers]
    found = gaps((listed, len(numbers)), f'2026-12-0{since}' if since else '', asking)
    assert found == ([f'runs are missing on GitHub, so their results are unknown: numbers {missing}'] if missing else [])


@pytest.mark.parametrize(('number', 'asking'), [(52538069811, 0), (1, 52538069811)])
def test_run_numbers_that_cannot_be_right_are_red_without_being_listed(number, asking):
    def too_many(*bounds):
        raise AssertionError(f'expands {bounds}')
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(attempt_rule, 'range', too_many, raising=False)
        found = gaps(([{'run_number': number, 'created_at': ''}], 1), '', asking)
    assert len(found) == 1 and found[0].startswith('run numbers not plausible: 525380698')


@pytest.mark.parametrize(('until', 'said'), [(1001, 'runs are missing on GitHub'), (1002, 'run numbers not plausible: 1001 are missing between 0 and 1002')])
def test_a_thousand_missing_runs_are_still_listed(until, said):
    assert [found.startswith(said) for found in attempt_rule.missing_numbers({until}, 0, until)] == [True]


def test_a_long_history_without_a_gap_is_plausible():
    assert attempt_rule.missing_numbers(set(range(1, 5001)), 0, 5001) == []


def test_runs_github_counts_but_does_not_list_are_a_gap():
    listed = every_run('https://api/workflows/x.yml', lambda url: {'workflow_runs': [{'id': 1, 'run_number': 1, 'created_at': ''}], 'total_count': 2})
    assert gaps(listed, '') == ['GitHub counts 2 runs, but 1 were read']


@pytest.mark.parametrize('typed', ['sha256:' + 'ab' * 32, 'AB' * 32, 'SHA256:' + 'Ab' * 32])
def test_a_digest_is_found_however_it_was_typed(typed):
    assert digests_in(f'Soak {typed} (strict)') == ['sha256:' + 'ab' * 32]
    assert digests_in('Soak ' + 'ab' * 33) == [] and digests_in(None) == []


@pytest.mark.parametrize(('tested', 'comparison'), [
    (Server('image', 'source'), SAME), (Server('rebuilt', 'source'), SAME), (Server('image', 'other'), SAME),
    (Server(None, 'source'), SAME), (Server('other', 'other'), OTHER), (Server(None, 'other'), OTHER),
    (Server('other', None), UNKNOWN), (Server(), UNKNOWN), (None, None)])
def test_a_rebuild_of_the_same_source_is_the_same_server(tested, comparison):
    assert compared(Server('image', 'source'), tested) == comparison
    assert counts_against(comparison) == (comparison in (SAME, UNKNOWN))


def test_a_candidate_without_an_image_matches_no_run_by_that():
    assert compared(Server(None, 'source'), Server(None, 'other')) == OTHER
    assert compared(Server(None, None), Server(None, None)) == UNKNOWN


SHARED_QUEUES = {'gate-contract.yml', 'gate-contract-live.yml', 'gate-sbom.yml', 'gate-security.yml'}


def test_every_producer_here_checks_its_inputs_before_it_works():
    workflows = promise.ROOT / '.github' / 'workflows'
    built = [row['producer'] for row in promise.load_contract()['rows'] if row['producer']['state'] == 'built']
    names = {name for producer in built if producer.get('repo') == 'honua-io/honua-release' for name in producer['workflows']}
    for name in names:
        workflow = yaml.safe_load((workflows / name).read_text(encoding='utf-8'))
        assert set(INPUT_CHECKS) & {step.get('name') for job in workflow['jobs'].values() for step in job.get('steps', [])}, name
        assert workflow['concurrency']['cancel-in-progress'] is False, f'{name}: a second dispatch would cancel a running one'
        assert name not in SHARED_QUEUES or workflow['concurrency']['queue'] == 'max', f'{name}: a third dispatch would replace a waiting one'


def test_a_dispatch_refused_because_another_run_was_active_never_began():
    refused = job(('Set up job', 'success'), ('Refuse a dispatch while another run is active', 'failure'), ('Refuse a lock', 'skipped'))
    assert never_began('failure', [refused, WAITED | {'conclusion': 'skipped'}]) == 'another run was active'


def test_a_long_history_is_read_back_to_the_asked_time_and_still_shows_its_gaps():
    numbers = [number for number in range(900, 0, -1) if number != 850]
    runs = [{'id': number, 'run_number': number, 'created_at': f'2026-12-10T{number // 60:02}:{number % 60:02}:00Z'}
            for number in numbers]
    pages = []

    def read(url):
        page = int(url.split('&page=')[1].split('&')[0])
        pages.append(page)
        return {'workflow_runs': runs[(page - 1) * 100:page * 100], 'total_count': len(runs)}
    listed = every_run('workflow', read, runs[150]['created_at'])
    assert pages == [1, 2] and [run['id'] for run in listed[0]] == numbers[:200]
    assert gaps(listed, runs[80]['created_at']) == ['runs are missing on GitHub, so their results are unknown: numbers 850']
    assert gaps(listed, runs[40]['created_at']) == [] and len(every_run('workflow', read)[0]) == len(runs)
