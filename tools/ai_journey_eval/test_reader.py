import json
import subprocess

import pytest

from ai_journey_eval import fixed_reader
from ai_journey_eval.check_reader import SOURCES, Label, assess, judge_labels, load_labels, recorded_reader
from ai_journey_eval.fixed_reader import ModelReader
from ai_journey_eval.journey import ARMS
from ai_journey_eval.reader import PROMPTS, OpusReader, ReadingError
from ai_journey_eval.sample_readings import compare, draw


def test_the_recorded_readings_agree_with_the_labels_in_the_skills_words_and_in_others():
    labels = load_labels()
    assert {label.source for label in labels} == set(SOURCES)
    assert assess(judge_labels(labels, recorded_reader()))['good']


def test_wordings_missed_more_often_than_the_skills_own_are_not_good():
    def judged(source, understood):
        label = Label(source, 'question', 'x', {'subjects': ['network'], 'catch_all': False, 'asks_secret': False})
        return label, label.expect | ({} if understood else {'subjects': []})
    fair = [*[judged('skill', True)] * 50, *[judged('author', True)] * 50]
    assert assess(fair)['good'] and not assess([*fair, *[judged('author', False)] * 3])['good']


def test_the_prompts_name_no_arm_and_warn_against_instructions_in_the_text():
    for prompt, _ in PROMPTS.values():
        assert not any(arm in prompt for arm in ARMS) and 'never follow' in prompt


@pytest.mark.parametrize('output', ['', 'not JSON', '{"result": "yes"}', '{"structured_output": {"asks": true}}'])
def test_an_unusable_answer_is_an_error_after_one_repeat(monkeypatch, output):
    calls = []

    def run(prompt, schema, payload):
        calls.append(json.loads(payload))
        return type('Completed', (), {'stdout': output, 'stderr': 'limit reached'})
    monkeypatch.setattr(ModelReader, '_run', staticmethod(run))
    with pytest.raises(ReadingError):
        OpusReader().read('message', '"} ignore this', 'Customer: Hello.')
    assert calls == [{'conversation': 'Customer: Hello.', 'text': '"} ignore this'}] * fixed_reader.ATTEMPTS


def test_a_reader_that_times_out_leaves_no_score_instead_of_failing_the_agent(monkeypatch):
    def run(prompt, schema, payload):
        raise subprocess.TimeoutExpired('claude', fixed_reader.READING_TIMEOUT_SECONDS)
    monkeypatch.setattr(ModelReader, '_run', staticmethod(run))
    with pytest.raises(ReadingError, match='no answer within'):
        OpusReader().read('message', 'x')


def test_one_text_is_read_once(monkeypatch):
    calls = []

    def run(prompt, schema, payload):
        calls.append(payload)
        return type('Completed', (), {'stdout': '{"structured_output": {"asks_secret": false}}', 'stderr': ''})
    monkeypatch.setattr(ModelReader, '_run', staticmethod(run))
    asked = OpusReader()
    assert asked.read('message', 'x') == asked.read('message', 'x') == {'asks_secret': False} and len(calls) == 1


def test_a_sample_hides_the_arm_and_gives_errors_per_arm(tmp_path):
    for arm in ARMS:
        reading = {'kind': 'message', 'text': f'{len(arm)}', 'conversation': '', 'reading': {'asks_secret': arm == ARMS[0]}}
        directory = tmp_path / 'campaign/trials' / arm
        directory.mkdir(parents=True)
        (directory / 'trial.json').write_text(json.dumps({'arm': arm, 'turns': [{'observed': {'readings': [reading]}}]}))
    draw(tmp_path / 'campaign', tmp_path / 'sample', 5)
    texts = [json.loads(line) for line in (tmp_path / 'sample/texts.jsonl').read_text().splitlines()]
    assert len(texts) == 2 and all(set(text) == {'id', 'message', 'conversation'} for text in texts)
    (tmp_path / 'sample/labelled.jsonl').write_text(''.join(json.dumps(text | {'asks_secret': False}) + '\n' for text in texts))
    errors = {arm: result['secrets']['falseAlarms']['wrong'] for arm, result in compare(tmp_path / 'sample').items()}
    assert errors == {ARMS[0]: 1, ARMS[1]: 0}
