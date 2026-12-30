"""The verdict for the summary page of the run that gives it."""

from __future__ import annotations

from typing import Any


def render_verdict(verdict: dict[str, Any]) -> str:
    return "\n".join([
        f"## Soak verdict: **{verdict['overall'].upper().replace('_', ' ')}**", "",
        *[f"- {text}" for text in (*verdict["reasons"], *verdict["missingProof"])], "",
        *_attempts(verdict), *_excuses(verdict), *_red_of_earlier_servers(verdict), *_not_counted(verdict["notCounted"]),
        *[f"{text}\n" for text in verdict["notices"]]])


def _attempts(verdict: dict[str, Any]) -> list[str]:
    rows = [f"| {item['runId']} | {item['part']} | {item['attempt']} | {item['commit'][:8]} | {item['result']} |"
            for item in verdict["attempts"]]
    return [f"Every soak attempt of this image: {len(rows)}", "", "| Run | Part | Attempt | Commit | Result |",
            "| --- | --- | --- | --- | --- |", *rows, ""]


def _excuses(verdict: dict[str, Any]) -> list[str]:
    actor = (verdict.get("decision") or {}).get("triggeringActor", "nobody the tool can name")
    items = {item["attempt"]: item for item in verdict["attempts"]}
    lines = [f"- Attempt {token} of run {items[token]['runId']}, to be proven by run {verdict['provingRun']}, according to "
             f"{actor}: AWS refused a call: {text}. It found: {'; '.join(items[token]['problems']) or 'nothing'}"
             for token, text in verdict["excuses"].items()]
    return [*lines, ""] if lines else []


def _red_of_earlier_servers(verdict: dict[str, Any]) -> list[str]:
    """What earlier commits of the server left behind, so that a new commit does not hide it."""
    items, explanations = verdict["earlierServers"], verdict["explanations"]
    lines = [f"- Attempt {item['attempt']} of run {item['runId']}, server commit {item['serverSource'][:8]}: "
             f"{'; '.join(item['problems'])}. Explanation: {explanations.get(item['attempt'], 'none given')}"
             for item in items]
    return [f"Red attempts of earlier server commits: {len(items)}. They do not count here.", "", *lines, ""]


def _not_counted(entries: list[dict[str, Any]]) -> list[str]:
    if not entries:
        return ["Runs that tested nothing: 0", ""]
    rows = [f"| {item['runId']} | {item['part'] or ''} | {item['attempt']} | {item['actor']} | {item['conclusion']} | "
            f"{item['reason']} |" for item in entries]
    return [f"Runs that tested nothing: {len(rows)}. They do not count.", "",
            "| Run | Part | Attempt | Started by | Ended | Reason |", "| --- | --- | --- | --- | --- | --- |", *rows, ""]
