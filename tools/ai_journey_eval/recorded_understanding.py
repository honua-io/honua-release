"""For tests: the recorded readings of the labelled texts, whatever was said before them. No model is called."""
from __future__ import annotations

from ai_journey_eval.check_reader import recorded_reader
from ai_journey_eval.reader import ReadingError
from ai_journey_eval.rehearse_install import PlainReader


class RecordedUnderstanding:
    def __init__(self) -> None:
        self._readings = {(entry['kind'], entry['text']): entry['reading'] for entry in recorded_reader().recorded}
        self._plain = PlainReader()

    def read(self, kind: str, text: str, conversation: str = '') -> dict:
        first_line = text.split('\n```')[0]
        if reading := self._readings.get((kind, text)) or self._readings.get((kind, first_line)):
            return reading
        if kind in PlainReader.KINDS:
            return self._plain.read(kind, text)
        raise ReadingError(f'label and record this {kind} first: {text!r}')
