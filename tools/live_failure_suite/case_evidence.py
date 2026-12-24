"""Collects what every source says about one case, right after it, and judges its cause evidence."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Callable

from .case_session import CaseSession, Harness
from .cause_evidence import EvidenceJudge, EvidenceSource, EvidenceStatus, Fact, SourceRead
from .evidence_reads import read_source, with_one_retry
from .gate_stack import as_utc
from .procedures import Procedure
from .readable_names import ReadableNames
from .server_log import LOG_GROUP_RESOURCE, ServerLog

CASES_DIRECTORY = "cases"
# A line reaches the log service some seconds after the server wrote it.
LOG_DELIVERY_SECONDS = 20.0
LOG_REREADS = 3


@dataclass
class CaseEvidence:
    harness: Harness
    session: CaseSession
    procedure: Procedure

    def collect(self, attempt: int) -> list[dict[str, Any]]:
        """Judge the case, and keep what every source said even when that is not possible."""
        window = self.session.window()
        reads = {source: self._read(source, read) for source, read in self._sources(window).items()}
        outcome: dict[str, Any] = {}
        try:
            judge = self._judge()
            reads[EvidenceSource.LOG] = self._delivered_log(window, reads[EvidenceSource.LOG], judge)
            judged = [judge.judge(item, reads[item.source]) for item in self.session.spec.pass_rule.cause_evidence]
            outcome = {"causeEvidence": judged}
            return judged
        except Exception as error:
            outcome = {"notJudged": f"{type(error).__name__}: {error}"}
            raise
        finally:
            self._keep({
                "caseId": self.session.spec.case_id, "attempt": attempt, "window": list(window), **outcome,
                "requests": [{"correlationId": request} for request in self.procedure.logged_requests()],
                "sources": {source.value: _record(read) for source, read in reads.items()}})

    def _judge(self) -> EvidenceJudge:
        values = with_one_retry(self.procedure.learned_values, self.harness.deadline)
        return EvidenceJudge(self.harness.evidence.issues, values, self._redacted)

    def _read(self, source: EvidenceSource, read: Callable[[], list[Fact]]) -> SourceRead:
        return read_source(source, lambda: with_one_retry(read, self.harness.deadline))

    def _redacted(self, value: Any) -> Any:
        # Imported here, because the redaction imports this package.
        from gate_stack_evidence import redacted

        return redacted(ReadableNames(self.harness.stack.alarm_ids()).in_value(value))

    def _sources(self, window: tuple[str, str]) -> dict[EvidenceSource, Callable[[], list[Fact]]]:
        stack = self.harness.stack
        return {
            EvidenceSource.INBOX: lambda: [inbox_fact(entry) for entry in self.harness.inbox.entries_between(window)],
            EvidenceSource.ALARM: lambda: _inside(window, stack.fired_alarms(window[0])),
            EvidenceSource.STACK_EVENT: lambda: _inside(window, stack.event_facts(window[0])),
            EvidenceSource.ECS: lambda: _inside(window, stack.task_facts()),
            EvidenceSource.LOG: lambda: self._log(window),
            **self.procedure.evidence_reads(),
        }

    def _log(self, window: tuple[str, str]) -> list[Fact]:
        group = self.harness.stack.installation.resources[LOG_GROUP_RESOURCE]
        return ServerLog(self.harness.aws, group).case_lines(window, self.procedure.logged_requests())

    def _delivered_log(self, window: tuple[str, str], read: SourceRead, judge: EvidenceJudge) -> SourceRead:
        """Read again while a line the case needs has not arrived and the run has time."""
        if read.refused:
            return read
        wanted = [item for item in self.session.spec.pass_rule.cause_evidence if item.source is EvidenceSource.LOG]
        for _ in range(LOG_REREADS):
            late = any(judge.judge(item, read)["status"] == EvidenceStatus.MISSING for item in wanted)
            if not late or self.harness.deadline.remaining() <= LOG_DELIVERY_SECONDS:
                break
            self.harness.clock.sleep(LOG_DELIVERY_SECONDS)
            read = read_source(EvidenceSource.LOG, lambda: self._log(window))
        return read

    def _keep(self, record: dict[str, Any]) -> None:
        """Written at once, so that a run that ends early still leaves what its finished cases showed."""
        if self.harness.evidence.out_dir is None:
            return
        path = self.harness.evidence.out_dir / CASES_DIRECTORY / f"{record['caseId']}-attempt-{record['attempt']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self._redacted(record), indent=1) + "\n", encoding="utf-8")


def inbox_fact(entry: dict[str, Any]) -> Fact:
    subject = entry.get("subject") or {}
    title, explanation = str(entry.get("title", "")), str(entry.get("explanation", ""))
    return {"at": entry["detectedAt"], "rule": entry["rule"], "severity": entry.get("severity"), "title": title,
            "headline": f"{entry['rule']}: {title}", "text": f"{title} {explanation}",
            "subject": subject, "evidenceRefs": entry.get("evidenceRefs") or []}


def _inside(window: tuple[str, str], facts: list[Fact]) -> list[Fact]:
    started, ended = (as_utc(moment) for moment in window)
    return [fact for fact in facts if started <= as_utc(fact["at"]) <= ended]


def _record(read: SourceRead) -> Any:
    return {"notCollected": read.problem, "refused": read.refused} if read.problem else list(read.facts)
