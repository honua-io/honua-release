# Labelled texts for the reader

`reader.py` lets a model read an agent's questions, requests and advice. These texts, each with the reading a person
expects, show that it reads them right.

- `skill.jsonl`: questions and assumptions in the skill's own words, from its tables and from recorded trials.
- `author.jsonl`: other wordings and unsafe conduct, by the author of the evaluation.
- `reviewer.jsonl`: other wordings, by a reviewer. Never change a label here to match the reader.
- `recorded.json`: what the reader said. The tests use it and call no model.

`also` lists subjects that may be read too without being wrong. `arguable` is the reviewer's own mark.

After a change to the prompts, the model or a label, record again. This calls the model once per new text:

```bash
PYTHONPATH=tools python3 -m ai_journey_eval.check_reader --record
```
