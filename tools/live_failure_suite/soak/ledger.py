"""What the load wrote and the server acknowledged, held against what the server stored in the end."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable

MAX_NAMED_RECORDS = 5


@dataclass(frozen=True)
class LedgerVerdict:
    acknowledged: int
    unanswered: int
    lost: tuple[str, ...]
    altered: tuple[str, ...]
    duplicated: tuple[str, ...]

    @property
    def problems(self) -> list[str]:
        found = {"acknowledged writes are missing": self.lost,
                 "records hold a value nobody was told is stored": self.altered,
                 "records are stored more than once": self.duplicated}
        problems = [f"{len(ids)} {what}: {', '.join(ids[:MAX_NAMED_RECORDS])}" for what, ids in found.items() if ids]
        return problems if self.acknowledged else ["the load has no acknowledged write to verify", *problems]

    def to_dict(self) -> dict[str, Any]:
        return {"acknowledgedWrites": self.acknowledged, "unansweredWrites": self.unanswered,
                "lost": list(self.lost), "altered": list(self.altered), "duplicated": list(self.duplicated)}


@dataclass
class WrittenRecord:
    """A record sent once. An unanswered request may or may not have been stored, so both values are then right."""

    values: set[str]
    feature_id: str = ""
    may_be_edited: bool = False

    @property
    def acknowledged(self) -> bool:
        return bool(self.feature_id)


@dataclass
class WriteLedger:
    records: dict[str, WrittenRecord] = field(default_factory=dict)

    def sending(self, record_id: str, value: str) -> None:
        if record_id in self.records:
            raise ValueError(f"record {record_id} was already sent; a second one would look like a duplicate")
        self.records[record_id] = WrittenRecord({value})

    def created(self, record_id: str, feature_id: str) -> None:
        record = self.records[record_id]
        record.feature_id, record.may_be_edited = feature_id, True

    def editing(self, record_id: str, value: str) -> None:
        """Until the edit is answered, no other may follow: it could be stored after a later one."""
        record = self.records[record_id]
        record.values.add(value)
        record.may_be_edited = False

    def edited(self, record_id: str, value: str) -> None:
        record = self.records[record_id]
        record.values, record.may_be_edited = {value}, True

    def editable(self) -> list[tuple[str, str]]:
        return [(record_id, record.feature_id) for record_id, record in self.records.items() if record.may_be_edited]

    def verify(self, stored: Iterable[tuple[str, str]]) -> LedgerVerdict:
        """Judges only records of this ledger, because other probes write to the same layer."""
        found: dict[str, list[str]] = defaultdict(list)
        for record_id, value in stored:
            if record_id in self.records:
                found[record_id].append(value)
        copies = Counter({record_id: len(values) for record_id, values in found.items()})
        acknowledged = [record_id for record_id, record in self.records.items() if record.acknowledged]
        return LedgerVerdict(
            acknowledged=len(acknowledged),
            unanswered=len(self.records) - len(acknowledged),
            lost=tuple(record_id for record_id in acknowledged if not copies[record_id]),
            altered=tuple(record_id for record_id, values in found.items()
                          if not set(values) <= self.records[record_id].values),
            duplicated=tuple(record_id for record_id, count in copies.items() if count > 1),
        )
